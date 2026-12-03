# PMM Mister L1 Tiny 子做市周期 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在 L1 内部增加默认关闭的 Tiny BUY/SELL 子做市周期，支持成对撤单、独立 Tiny TP、跨 L1 代次保留，以及价格不变的剩余数量合并。

**Architecture:** 在 Controller 内增加纯状态协调器，Tiny 订单复用 PositionExecutor；通过显式 ExecutorAction 完成入场收尾与跨 Executor 合并。L1 Executor 保存分来源虚拟退出仓位，RecoveryStore 原子保存 Tiny 状态，Condor 复用现有恢复状态通道。

**Tech Stack:** Python 3.13、Pydantic v2、Hummingbot 2.17.0 PositionExecutor、pytest、Binance Paper Trade、现有 RecoveryStore/MQTT/Condor。

设计依据：`docs/superpowers/specs/2026-11-29-pmm-mister-tiny-l1-design.md`

## Global Constraints

- Tiny 默认 `tiny_enabled=false`；禁用时应保持现有策略与恢复行为不变。
- 不新建 TinyExecutor，不修改 L2 行为，不重新计算合并 TP 价格。
- 合并必须同时满足父 L1 已成交和 Tiny TP 超出新 L1 范围；L1 TP 价格始终不变。
- 只使用当前剩余数量；同一 `merge_id` 只能应用一次。
- 合并后 Tiny 完全继承 L1 TP 的 refresh、effectivization、loss exit、风控和恢复。
- 普通 L1 刷新不启动 Tiny 冷却；实际成交周期结束后需同时等待新 L1 代次和冷却。
- 先写失败测试并确认失败原因，再写最小实现；每个任务独立回归并提交。
- 未经用户再次明确授权，不启用实盘 Tiny，不修改实盘配置，不重启实盘 Bot。

---

## File Structure

- Create `controllers/generic/pmm_mister_tiny.py`：纯状态模型、L1 范围与保留/冷却决策，不直接下单。
- Create `hummingbot/strategy_v2/executors/position_executor/tiny.py`：Tiny Executor 元数据、虚拟退出仓位与合并收据。
- Modify `controllers/generic/pmm_mister_loss_exit.py`：配置、L1/Tiny 动作协调、隔离和遥测。
- Modify `hummingbot/strategy_v2/executors/position_executor/data_types.py`：可选 Tiny Executor 配置。
- Modify `hummingbot/strategy_v2/executors/position_executor/position_executor.py`：Tiny 入场收尾、TP 合并与虚拟仓位。
- Modify `hummingbot/strategy_v2/executors/position_executor/recovery.py`：Tiny 运行时快照恢复。
- Modify `hummingbot/strategy_v2/models/executor_actions.py`：显式 Tiny 动作。
- Modify `hummingbot/strategy_v2/executors/executor_orchestrator.py`：Tiny 动作路由。
- Modify `hummingbot/strategy_v2/controllers/executor_recovery.py`：可选 Coordinator 状态校验。
- Create `tests/tiny_config_regression.py`、`tests/tiny_coordinator_regression.py`、`tests/tiny_executor_regression.py`、`tests/tiny_merge_regression.py`、`tests/tiny_recovery_regression.py`。
- Modify `controllers/generic/pmm_mister_loss_exit.example.yml`：默认关闭的 Tiny 示例。

### Task 1: Tiny 配置、元数据与报价约束

**Files:**
- Create: `hummingbot/strategy_v2/executors/position_executor/tiny.py`
- Modify: `controllers/generic/pmm_mister_loss_exit.py:25-77`
- Modify: `hummingbot/strategy_v2/executors/position_executor/data_types.py:98-125`
- Modify: `controllers/generic/pmm_mister_loss_exit.example.yml`
- Test: `tests/tiny_config_regression.py`

**Interfaces:**
- Produces: `TinyExecutionConfig(cycle_id, parent_l1_executor_id, parent_l1_generation, side)`。
- Produces: `PositionExecutorConfig.tiny: Optional[TinyExecutionConfig]`。
- Produces: `PMMisterLossExitConfig.tiny_price(reference_price: Decimal, side: TradeType) -> Decimal`。
- Consumes: 现有 `buy_spreads[0]`、`sell_spreads[0]` 和 `min_order_amount_quote`。

- [ ] **Step 1: 写配置与元数据失败测试**

```python
from decimal import Decimal
import pytest
from hummingbot.core.data_type.common import OrderType, TradeType
from order_budget_controller_regression import make_config


def test_tiny_defaults_disabled_and_prices_stay_inside_l1():
    config = make_config()
    assert config.tiny_enabled is False
    assert config.tiny_order_type == OrderType.LIMIT_MAKER

    enabled = make_config(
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
        )


def test_disabled_tiny_does_not_require_parameter_changes():
    config = make_config(tiny_enabled=False, tiny_buy_spread="0.9")
    assert config.tiny_enabled is False
```

- [ ] **Step 2: 运行测试确认因缺少 Tiny 字段失败**

Run: `python -m pytest tests/tiny_config_regression.py -q`  
Expected: FAIL，出现 `TypeError` 或 `AttributeError`，不是测试语法错误。

- [ ] **Step 3: 实现不可变 Tiny Executor 元数据**

```python
# hummingbot/strategy_v2/executors/position_executor/tiny.py
from pydantic import BaseModel, ConfigDict
from hummingbot.core.data_type.common import TradeType


class TinyExecutionConfig(BaseModel):
    cycle_id: str
    parent_l1_executor_id: str
    parent_l1_generation: int
    side: TradeType
    model_config = ConfigDict(frozen=True)
```

在 `PositionExecutorConfig` 增加：

```python
from hummingbot.strategy_v2.executors.position_executor.tiny import TinyExecutionConfig

tiny: Optional[TinyExecutionConfig] = None
```

- [ ] **Step 4: 实现 Controller 配置与报价函数**

新增字段：

```python
tiny_enabled: bool = Field(default=False, json_schema_extra={"is_updatable": True})
tiny_buy_spread: Decimal = Field(default=Decimal("0.001"), gt=0)
tiny_sell_spread: Decimal = Field(default=Decimal("0.001"), gt=0)
tiny_buy_amount_quote: Decimal = Field(default=Decimal("10"), gt=0)
tiny_sell_amount_quote: Decimal = Field(default=Decimal("10"), gt=0)
tiny_take_profit: Decimal = Field(default=Decimal("0.004"), gt=0)
tiny_cooldown_time: int = Field(default=300, ge=0)
tiny_order_type: OrderType = Field(default=OrderType.LIMIT_MAKER)
```

在 `PMMisterLossExitConfig.validate_loss_exit()` 之后增加独立校验，并仅在启用时比较 L1：

```python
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
```

在示例 YAML 加入 `tiny_enabled: false` 和上述默认值，其他示例参数不变。

- [ ] **Step 5: 回归并提交**

Run: `python -m pytest tests/tiny_config_regression.py tests/order_budget_controller_regression.py -q`  
Expected: PASS。

```bash
git add controllers/generic/pmm_mister_loss_exit.py \
  controllers/generic/pmm_mister_loss_exit.example.yml \
  hummingbot/strategy_v2/executors/position_executor/tiny.py \
  hummingbot/strategy_v2/executors/position_executor/data_types.py \
  tests/tiny_config_regression.py
git commit -m "feat: add disabled Tiny configuration"
```

### Task 2: 纯 TinyCoordinator 状态机与保留矩阵

**Files:**
- Create: `controllers/generic/pmm_mister_tiny.py`
- Test: `tests/tiny_coordinator_regression.py`

**Interfaces:**
- Produces: `TinyState`、`TinyBand`、`TinyTpView`、`TinyDecision`。
- Produces: `TinyCoordinator.decide_l1(band, now, tp, budget_allowed) -> TinyDecision`。
- Produces: `note_entry_filled()`、`note_tp_closed()`、`note_merged()`、`can_start()`。
- Consumes: Task 1 的 generation 和 cycle ID；本任务不访问 Connector。

- [ ] **Step 1: 写保留矩阵、冷却与方向测试**

```python
from decimal import Decimal
from controllers.generic.pmm_mister_tiny import (
    TinyBand, TinyCoordinator, TinyState, TinyTpView,
)


def band(generation=2):
    return TinyBand(
        generation=generation,
        buy_executor_id="l1-buy-2", sell_executor_id="l1-sell-2",
        buy_price=Decimal("690"), sell_price=Decimal("710"),
    )


def open_tp(price="705", filled=False):
    return TinyTpView(
        cycle_id="tiny-1", source_executor_id="tiny-buy-1",
        parent_l1_executor_id="l1-buy-1", parent_l1_filled=filled,
        price=Decimal(price), status="OPEN",
    )


def test_only_filled_parent_and_outside_tp_prepares_merge():
    coordinator = TinyCoordinator()
    assert coordinator.decide_l1(band(), 100, open_tp("705", False), True).retain_tp
    assert coordinator.decide_l1(band(), 100, open_tp("720", False), True).retain_tp
    assert coordinator.decide_l1(band(), 100, open_tp("705", True), True).retain_tp
    decision = coordinator.decide_l1(band(), 100, open_tp("720", True), True)
    assert decision.prepare_merge
    assert decision.merge_cycle_id == "tiny-1"


def test_tp_close_requires_new_generation_and_cooldown():
    coordinator = TinyCoordinator()
    assert coordinator.decide_l1(band(1), 90, None, True).create_entries
    coordinator.note_tp_closed("tiny-1", now=100, cooldown_seconds=60)
    assert not coordinator.can_start(generation=2, now=159)
    assert not coordinator.can_start(generation=1, now=160)
    assert coordinator.can_start(generation=2, now=160)


def test_budget_only_skips_new_tiny_entries():
    coordinator = TinyCoordinator()
    decision = coordinator.decide_l1(band(), 100, None, False)
    assert not decision.create_entries
    assert decision.reason == "budget"
```

- [ ] **Step 2: 确认测试因模块不存在失败**

Run: `python -m pytest tests/tiny_coordinator_regression.py -q`  
Expected: FAIL，缺少 `controllers.generic.pmm_mister_tiny`。

- [ ] **Step 3: 实现纯数据模型**

```python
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
```

- [ ] **Step 4: 实现冷却与 L1 决策**

```python
class TinyCoordinator:
    def __init__(self):
        self.state = TinyState.WAIT_L1
        self.generation = 0
        self.not_before_generation = 0
        self.cycle_id = None
        self.cooldown_until = 0.0
        self.applied_merge_ids = set()
        self.last_error = None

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
        self.cycle_id = cycle_id
        self.applied_merge_ids.add(merge_id)
        self.state = TinyState.MERGED
        self.not_before_generation = self.generation
        self.cooldown_until = now + cooldown_seconds
```

- [ ] **Step 5: 回归并提交**

Run: `python -m pytest tests/tiny_coordinator_regression.py -q`  
Expected: PASS。

```bash
git add controllers/generic/pmm_mister_tiny.py tests/tiny_coordinator_regression.py
git commit -m "feat: add Tiny lifecycle coordinator"
```

### Task 3: Tiny 动作、路由与 PositionExecutor 入场收尾

**Files:**
- Modify: `hummingbot/strategy_v2/models/executor_actions.py`
- Modify: `hummingbot/strategy_v2/executors/executor_orchestrator.py:531-660`
- Modify: `hummingbot/strategy_v2/executors/position_executor/position_executor.py`
- Test: `tests/tiny_executor_regression.py`

**Interfaces:**
- Produces: `FinishTinyEntryAction(executor_id, cycle_id)`。
- Produces: `PositionExecutor.finish_tiny_entry(cycle_id: str) -> bool`。
- Produces: `custom_info["tiny_entry_finished"]`、`tiny_filled_amount`、`tiny_cost_quote`。
- Consumes: Task 1 的 `config.tiny.cycle_id`。

- [ ] **Step 1: 写首次成交收尾和零成交退出测试**

```python
from decimal import Decimal
from hummingbot.strategy_v2.executors.position_executor.tiny import TinyExecutionConfig
from hummingbot.core.data_type.common import TradeType
from order_budget_executor_regression import make_executor


def attach_tiny(executor):
    executor.config.tiny = TinyExecutionConfig(
        cycle_id="tiny-1", parent_l1_executor_id="l1-1",
        parent_l1_generation=1, side=TradeType.BUY,
    )
    return executor


def test_finish_entry_cancels_remaining_without_market_close():
    executor = attach_tiny(make_executor())
    executor.place_open_order()
    assert executor.finish_tiny_entry("tiny-1")
    assert executor._tiny_entry_finished
    executor._strategy.cancel.assert_called_once()
    executor._strategy.sell.assert_not_called()


def test_finish_entry_rejects_wrong_cycle():
    executor = attach_tiny(make_executor())
    assert not executor.finish_tiny_entry("other-cycle")


def test_zero_fill_finishes_without_position_hold():
    executor = attach_tiny(make_executor())
    executor.finish_tiny_entry("tiny-1")
    assert executor._tiny_entry_finished
    assert executor._tiny_filled_amount == Decimal("0")
    assert executor.close_type.name == "COMPLETED"
```

- [ ] **Step 2: 运行并确认缺少动作和方法**

Run: `python -m pytest tests/tiny_executor_regression.py -q`  
Expected: FAIL，缺少 `finish_tiny_entry`。

- [ ] **Step 3: 添加动作模型与 Orchestrator 路由**

```python
class FinishTinyEntryAction(ExecutorAction):
    executor_id: str
    cycle_id: str
```

在 `execute_action()` 的 Tiny 分支调用统一查找逻辑：

```python
elif isinstance(action, FinishTinyEntryAction):
    executor = self._get_position_executor(action.controller_id, action.executor_id)
    executor.finish_tiny_entry(action.cycle_id)
```

`_get_position_executor()` 必须按 controller 和 executor ID 精确查找，不存在或类型不符时抛 `ValueError`，不创建替代订单。

- [ ] **Step 4: 实现实际成交账本与入场收尾**

初始化：

```python
self._tiny_entry_finished = False
self._tiny_filled_amount = Decimal("0")
self._tiny_filled_quote = Decimal("0")
self._tiny_fill_ids = set()
```

实现：

```python
def finish_tiny_entry(self, cycle_id: str) -> bool:
    if self.config.tiny is None or self.config.tiny.cycle_id != cycle_id:
        return False
    if self._tiny_entry_finished:
        return True
    self._tiny_entry_finished = True
    if self._tiny_filled_amount == 0 and self.open_filled_amount == 0:
        self.close_type = CloseType.COMPLETED
        self._status = RunnableStatus.SHUTTING_DOWN
    if self._open_order and self._open_order.order and self._open_order.order.is_open:
        self.cancel_open_order()
    return True
```

在 Tiny 入场成交事件中按 `exchange_trade_id` 去重累计 base/quote；`control_open_order()` 在 `_tiny_entry_finished` 时不得再下入场单。零成交 Executor 收尾为 COMPLETED，不得生成 POSITION_HOLD。

- [ ] **Step 5: 回归并提交**

Run: `python -m pytest tests/tiny_executor_regression.py tests/order_budget_executor_regression.py -q`  
Expected: PASS。

```bash
git add hummingbot/strategy_v2/models/executor_actions.py \
  hummingbot/strategy_v2/executors/executor_orchestrator.py \
  hummingbot/strategy_v2/executors/position_executor/position_executor.py \
  tests/tiny_executor_regression.py
git commit -m "feat: finish Tiny entries without market closing"
```

### Task 4: Controller 创建、成对跟随、DUAL_EXIT 与 level 隔离

**Files:**
- Modify: `controllers/generic/pmm_mister_loss_exit.py`
- Modify: `controllers/generic/pmm_mister.py:600-840`（仅增加标准 Executor 过滤入口）
- Test: `tests/tiny_executor_regression.py`

**Interfaces:**
- Produces: `build_tiny_executor_config(side, band, reference_price) -> Optional[PositionExecutorConfig]`。
- Produces: `tiny_actions_for_l1(band, reference_price, now) -> List[ExecutorAction]`。
- Produces: `standard_executor_info(executor) -> bool` 和 `tiny_executor_info(executor) -> bool`。
- Consumes: Tasks 1–3 的配置、Coordinator 和 FinishTinyEntryAction。

- [ ] **Step 1: 写创建、跟随和隔离失败测试**

```python
def test_tiny_config_uses_independent_amount_and_tp():
    controller = make_controller(make_config(
        tiny_enabled=True,
        buy_spreads=[0.0028], sell_spreads=[0.0028],
        tiny_buy_spread="0.001", tiny_sell_spread="0.001",
        tiny_buy_amount_quote="10", tiny_sell_amount_quote="12",
        tiny_take_profit="0.004",
    ))
    band = TinyBand(1, "l1-buy", "l1-sell", Decimal("698"), Decimal("702"))
    buy = controller.build_tiny_executor_config(TradeType.BUY, band, Decimal("700"))
    assert buy.triple_barrier_config.take_profit == Decimal("0.004")
    assert buy.triple_barrier_config.time_limit is None
    assert buy.triple_barrier_config.loss_exit is None
    assert buy.tiny.parent_l1_executor_id == "l1-buy"


def test_tiny_is_excluded_from_standard_level_analysis():
    assert standard_executor_info(SimpleNamespace(custom_info={"tiny_managed": False}))
    assert not standard_executor_info(SimpleNamespace(custom_info={"tiny_managed": True}))


def test_any_fill_finishes_both_entry_executors():
    controller = make_controller(make_config(tiny_enabled=True))
    actions = controller.finish_tiny_pair("tiny-1", "tiny-buy", "tiny-sell")
    assert {(a.executor_id, a.cycle_id) for a in actions} == {
        ("tiny-buy", "tiny-1"), ("tiny-sell", "tiny-1")
    }
```

- [ ] **Step 2: 确认缺少构建和过滤函数**

Run: `python -m pytest tests/tiny_executor_regression.py -q -k "tiny_config or isolation or pair"`  
Expected: FAIL。

- [ ] **Step 3: 实现 Tiny ExecutorConfig 构建**

```python
def build_tiny_executor_config(self, side, band, reference_price):
    if not self.config.tiny_enabled:
        return None
    price = self.market_data_provider.get_connector(self.config.connector_name).quantize_order_price(
        self.config.trading_pair, self.config.tiny_price(reference_price, side)
    )
    inside = band.buy_price < price < band.sell_price
    if not inside:
        return None
    quote = (self.config.tiny_buy_amount_quote if side == TradeType.BUY
             else self.config.tiny_sell_amount_quote)
    if quote < self.config.min_order_amount_quote:
        return None
    amount = quote / price
    parent_id = band.buy_executor_id if side == TradeType.BUY else band.sell_executor_id
    return PositionExecutorConfig(
        timestamp=self.market_data_provider.time(),
        level_id=f"tiny_{side.name.lower()}",
        connector_name=self.config.connector_name,
        trading_pair=self.config.trading_pair,
        side=side,
        entry_price=price,
        amount=amount,
        leverage=1,
        triple_barrier_config=TripleBarrierConfig(
            take_profit=self.config.tiny_take_profit,
            open_order_type=self.config.tiny_order_type,
            take_profit_order_type=self.config.tiny_order_type,
        ),
        tiny=TinyExecutionConfig(
            cycle_id=self._tiny_coordinator.cycle_id,
            parent_l1_executor_id=parent_id,
            parent_l1_generation=band.generation,
            side=side,
        ),
    )
```

实际下单前还须通过 connector 量化 amount，并再次检查 min notional；量化结果为 0 时返回 None。

- [ ] **Step 4: 集成标准/Tiny 过滤与成对动作**

```python
def standard_executor_info(executor) -> bool:
    return not executor.custom_info.get("tiny_managed", False)


def tiny_executor_info(executor) -> bool:
    return executor.custom_info.get("tiny_managed", False)


def finish_tiny_pair(self, cycle_id, buy_executor_id, sell_executor_id):
    return [
        FinishTinyEntryAction(controller_id=self.config.id,
                              executor_id=executor_id, cycle_id=cycle_id)
        for executor_id in (buy_executor_id, sell_executor_id)
    ]
```

标准 PMM 的 level analysis、refresh、effectivization 和 TP 距离过滤只读取 `standard_executor_info`。Tiny 持仓仍进入风险与余额。Coordinator 观察到两侧均有成交时进入 DUAL_EXIT，直到两侧 TP 全部完成或合并。

- [ ] **Step 5: 回归并提交**

Run: `python -m pytest tests/tiny_executor_regression.py tests/order_budget_controller_regression.py tests/no_budget_tp_cancel_regression.py -q`  
Expected: PASS。

```bash
git add controllers/generic/pmm_mister.py controllers/generic/pmm_mister_loss_exit.py \
  tests/tiny_executor_regression.py
git commit -m "feat: coordinate Tiny entries with L1"
```

### Task 5: Tiny TP 准备合并与 L1 虚拟退出仓位

**Files:**
- Modify: `hummingbot/strategy_v2/executors/position_executor/tiny.py`
- Modify: `hummingbot/strategy_v2/models/executor_actions.py`
- Modify: `hummingbot/strategy_v2/executors/position_executor/position_executor.py`
- Modify: `hummingbot/strategy_v2/executors/executor_orchestrator.py`
- Test: `tests/tiny_merge_regression.py`

**Interfaces:**
- Produces: `TinyExitLot`、`TinyMergeReceipt`。
- Produces: `prepare_tiny_merge()`、`merge_tiny_position()`、`finalize_tiny_merge()`、`restore_tiny_exit()`。
- Produces: L1 `merged_exit_lots` 和 `amount_to_close` 的合并分支。
- Consumes: Task 3 的 Tiny 成交账本和 Orchestrator 查找接口。

- [ ] **Step 1: 写价格不变、部分成交和幂等失败测试**

```python
def test_merge_uses_remaining_amount_and_keeps_l1_price():
    l1 = make_executor(amount=Decimal("1"))
    l1.place_take_profit_limit_order(Decimal("0.8"), Decimal("110"))
    applied = l1.merge_tiny_position(
        merge_id="merge-1", cycle_id="tiny-1", source_executor_id="tiny-source",
        remaining_amount=Decimal("0.08"), cost_quote=Decimal("7.92"),
    )
    assert applied
    assert l1._pending_l1_merge.price == Decimal("110")
    assert l1._pending_l1_merge.amount == Decimal("0.08")


def test_duplicate_merge_is_idempotent():
    l1 = make_executor()
    l1._applied_tiny_merge_ids.add("merge-1")
    l1._strategy.cancel.reset_mock()
    assert not l1.merge_tiny_position(
        "merge-1", "tiny-1", "source", Decimal("0.1"), Decimal("10")
    )
    l1._strategy.cancel.assert_not_called()


def make_exit_lots(l1_remaining, tiny_remaining):
    return {
        "l1": TinyExitLot(
            lot_id="l1", cycle_id=None, entry_quote=Decimal("80"),
            remaining_amount=Decimal(l1_remaining),
        ),
        "tiny-1": TinyExitLot(
            lot_id="tiny-1", cycle_id="tiny-1", entry_quote=Decimal("7.92"),
            remaining_amount=Decimal(tiny_remaining),
        ),
    }


def test_virtual_lot_allocation_conserves_amount():
    lots = make_exit_lots(l1_remaining="0.8", tiny_remaining="0.08")
    allocate_exit_fill(lots, Decimal("0.44"), Decimal("48.4"), Decimal("0.01"))
    assert sum(lot.remaining_amount for lot in lots.values()) == Decimal("0.44")
    assert sum(lot.exit_quote for lot in lots.values()) == Decimal("48.4")
```

测试还需覆盖：Tiny TP 撤单期间全部成交不发出 ready；L1 TP 已全部成交时 merge 返回 False；重复 merge_id 不增加数量。

- [ ] **Step 2: 确认缺少合并模型和方法**

Run: `python -m pytest tests/tiny_merge_regression.py -q`  
Expected: FAIL。

- [ ] **Step 3: 实现虚拟仓位数据模型**

```python
class TinyExitLot(BaseModel):
    lot_id: str
    cycle_id: Optional[str]
    entry_quote: Decimal
    remaining_amount: Decimal
    exited_amount: Decimal = Decimal("0")
    exit_quote: Decimal = Decimal("0")
    fees_quote: Decimal = Decimal("0")


class TinyMergeReceipt(BaseModel):
    merge_id: str
    cycle_id: str
    source_executor_id: str
    amount: Decimal
    price: Decimal


def allocate_exit_fill(lots, amount, quote, fees):
    active = [lot for lot in lots.values() if lot.remaining_amount > 0]
    total = sum(lot.remaining_amount for lot in active)
    if amount < 0 or amount > total:
        raise ValueError("exit fill exceeds merged remaining amount")
    base_left, quote_left, fees_left = amount, quote, fees
    for index, lot in enumerate(active):
        last = index == len(active) - 1
        ratio = lot.remaining_amount / total
        base = base_left if last else amount * ratio
        exit_quote = quote_left if last else quote * ratio
        fee = fees_left if last else fees * ratio
        lot.remaining_amount -= base
        lot.exited_amount += base
        lot.exit_quote += exit_quote
        lot.fees_quote += fee
        base_left -= base
        quote_left -= exit_quote
        fees_left -= fee
        if lot.remaining_amount < 0:
            raise ValueError("negative virtual lot remaining")
```

实现比例分配时使用分配前剩余总量；最后一个非零 lot 承担 Decimal 量化尾差，保证 base、quote 和 fee 总和精确守恒，不允许负剩余。

- [ ] **Step 4: 实现 Tiny 准备合并和 L1 合并状态**

Tiny Executor：

```python
def prepare_tiny_merge(self, cycle_id: str, merge_id: str) -> bool:
    if self.config.tiny is None or self.config.tiny.cycle_id != cycle_id:
        return False
    if self._tiny_merge_pending:
        return True
    if not self._take_profit_limit_order or not self._take_profit_limit_order.is_open:
        return False
    self._tiny_merge_pending = True
    self._tiny_merge_id = merge_id
    self.cancel_take_profit()
    return True
```

Tiny 撤单终态后发布 `tiny_merge_ready`、实际剩余数量、成本 quote、fill checkpoint 和原 Tiny TP 价格；剩余为 0 时发布 completed 而不是 ready。

L1 Executor 在已有开放 TP 时记录 `_pending_l1_merge` 并撤销 TP；只有撤单终态后才按原价格重挂。`amount_to_close` 在存在合并 lots 时返回所有 lots 剩余总和。重复 merge_id 返回 False 且不撤单。

新增动作字段：

```python
class PrepareTinyMergeAction(ExecutorAction):
    executor_id: str
    cycle_id: str
    merge_id: str


class MergeTinyPositionAction(ExecutorAction):
    executor_id: str
    source_executor_id: str
    cycle_id: str
    merge_id: str
    remaining_amount: Decimal
    cost_quote: Decimal


class FinalizeTinyMergeAction(ExecutorAction):
    executor_id: str
    cycle_id: str
    merge_id: str


class RestoreTinyExitAction(ExecutorAction):
    executor_id: str
    cycle_id: str
```

Finalize 只转移所有权并结束 Tiny Executor，不创建 POSITION_HOLD；Restore 按保存的原 Tiny TP 价格和实际剩余数量重新挂 TP。

- [ ] **Step 5: 回归并提交**

Run: `python -m pytest tests/tiny_merge_regression.py tests/position_executor_recovery_regression.py -q`  
Expected: PASS。

```bash
git add hummingbot/strategy_v2/executors/position_executor/tiny.py \
  hummingbot/strategy_v2/executors/position_executor/position_executor.py \
  hummingbot/strategy_v2/models/executor_actions.py \
  hummingbot/strategy_v2/executors/executor_orchestrator.py \
  tests/tiny_merge_regression.py
git commit -m "feat: merge Tiny exits into unchanged L1 TP"
```

### Task 6: Controller 合并编排、回退和统一生命周期

**Files:**
- Modify: `controllers/generic/pmm_mister_loss_exit.py`
- Modify: `hummingbot/strategy_v2/executors/position_executor/position_executor.py`
- Test: `tests/tiny_merge_regression.py`

**Interfaces:**
- Produces: `tiny_merge_actions() -> List[ExecutorAction]`。
- Produces: L1 `merged_tiny_remaining_amount`、`merged_tiny_cycle_ids`。
- Consumes: Task 2 的 merge 决策和 Task 5 的动作链。

- [ ] **Step 1: 写动作顺序与失败回退测试**

```python
from types import SimpleNamespace
from unittest.mock import MagicMock


def make_merge_ready_controller(parent_closed=False):
    controller = make_controller(make_config(tiny_enabled=True))
    coordinator = TinyCoordinator()
    coordinator.state = TinyState.MERGE_CANCELLING
    coordinator.cycle_id = "tiny-1"
    coordinator.merge_id = "merge-1"
    coordinator.merge_source_executor_id = "tiny-source"
    controller._tiny_coordinator = coordinator
    tiny = SimpleNamespace(id="tiny-source", custom_info={
        "tiny_merge_ready": True,
        "tiny_merge_remaining_amount": "0.08",
        "tiny_merge_cost_quote": "7.92",
    })
    parent = SimpleNamespace(
        id="l1-parent",
        custom_info={"close_type": "TAKE_PROFIT" if parent_closed else None},
    )
    controller._tiny_executor_by_id = MagicMock(return_value=tiny)
    controller._tiny_parent_l1_executor = MagicMock(return_value=parent)
    return controller


def make_l1_already_closed_controller():
    return make_merge_ready_controller(parent_closed=True)


def test_merge_waits_for_tiny_cancel_checkpoint():
    controller = make_controller(make_config(tiny_enabled=True))
    controller._tiny_coordinator = TinyCoordinator()
    controller._tiny_coordinator.state = TinyState.MERGE_CANCELLING
    controller._tiny_coordinator.merge_source_executor_id = "missing"
    controller._tiny_executor_by_id = MagicMock(return_value=SimpleNamespace(
        id="missing", custom_info={"tiny_merge_ready": False}
    ))
    assert controller.tiny_merge_actions() == []


def test_ready_checkpoint_targets_correct_parent_l1():
    controller = make_merge_ready_controller()
    actions = controller.tiny_merge_actions()
    assert len(actions) == 1
    action = actions[0]
    assert isinstance(action, MergeTinyPositionAction)
    assert action.executor_id == "l1-parent"
    assert action.remaining_amount == Decimal("0.08")


def test_l1_filled_before_merge_restores_original_tiny_tp():
    controller = make_l1_already_closed_controller()
    actions = controller.tiny_merge_actions()
    assert isinstance(actions[0], RestoreTinyExitAction)
    assert actions[0].executor_id == "tiny-source"
```

- [ ] **Step 2: 确认编排尚未实现**

Run: `python -m pytest tests/tiny_merge_regression.py -q -k "checkpoint or parent or restores"`  
Expected: FAIL。

- [ ] **Step 3: 实现严格动作顺序**

```python
def tiny_merge_actions(self):
    coordinator = self._tiny_coordinator
    if coordinator.state != TinyState.MERGE_CANCELLING:
        return []
    tiny = self._tiny_executor_by_id(coordinator.merge_source_executor_id)
    if tiny is None:
        coordinator.state = TinyState.RECONCILE
        return []
    info = tiny.custom_info
    if info.get("tiny_merge_completed"):
        coordinator.note_merged(
            coordinator.cycle_id, coordinator.merge_id,
            self.market_data_provider.time(), self.config.tiny_cooldown_time
        )
        return []
    if not info.get("tiny_merge_ready"):
        return []
    parent = self._tiny_parent_l1_executor(tiny)
    if parent is None or parent.custom_info.get("close_type"):
        return [RestoreTinyExitAction(
            controller_id=self.config.id,
            executor_id=tiny.id, cycle_id=coordinator.cycle_id,
        )]
    return [MergeTinyPositionAction(
        controller_id=self.config.id,
        executor_id=parent.id,
        source_executor_id=tiny.id,
        cycle_id=coordinator.cycle_id,
        merge_id=coordinator.merge_id,
        remaining_amount=Decimal(info["tiny_merge_remaining_amount"]),
        cost_quote=Decimal(info["tiny_merge_cost_quote"]),
    )]
```

L1 发布 merge receipt 后先发送 FinalizeTinyMergeAction，再调用 `note_merged()`。任何 UNKNOWN 或 checkpoint 回退均进入 RECONCILE，不发出新 Tiny Create。

- [ ] **Step 4: 验证合并后继承 L1 风控**

增加测试并确保：

```python
assert merged_l1.amount_to_close == l1_remaining + tiny_remaining
assert merged_l1.config.triple_barrier_config.take_profit == original_l1_tp
```

分别调用现有 effectivization、loss exit、early stop 和 POSITION_HOLD 路径，确认只有 L1 Executor 拥有实际退出订单，Tiny 账目同步扣减且没有额外 TP。合并成交分配不得改变 L1 TP price。

- [ ] **Step 5: 回归并提交**

Run: `python -m pytest tests/tiny_merge_regression.py tests/no_budget_tp_cancel_regression.py tests/recovery_coordinator_regression.py -q`  
Expected: PASS。

```bash
git add controllers/generic/pmm_mister_loss_exit.py \
  hummingbot/strategy_v2/executors/position_executor/position_executor.py \
  tests/tiny_merge_regression.py
git commit -m "feat: orchestrate Tiny merge lifecycle"
```

### Task 7: 原子恢复、合并幂等与 Condor 遥测

**Files:**
- Modify: `hummingbot/strategy_v2/controllers/executor_recovery.py`
- Modify: `hummingbot/strategy_v2/executors/position_executor/recovery.py`
- Modify: `controllers/generic/pmm_mister_loss_exit.py`
- Test: `tests/tiny_recovery_regression.py`

**Interfaces:**
- Produces: 可选 `payload["tiny_state"]` 和 Executor 快照中的 `tiny_runtime`、`merged_exit_lots`、`applied_tiny_merge_ids`。
- Produces: `TinyCoordinator.snapshot()` / `restore(data)`。
- Consumes: 现有 READY/BLOCKED 门控和 recovery_state MQTT 字段。

- [ ] **Step 1: 写旧文件兼容与合并中恢复失败测试**

```python
def test_old_payload_without_tiny_state_is_valid(tmp_path):
    payload = valid_payload()
    validate_recovery_payload(payload)
    assert "tiny_state" not in payload


def test_merge_checkpoint_restores_without_reapplying():
    coordinator = TinyCoordinator()
    coordinator.restore({
        "state": "MERGED", "cycle_id": "tiny-1", "generation": 2,
        "cooldown_until": 160, "applied_merge_ids": ["merge-1"],
    })
    assert coordinator.state == TinyState.MERGED
    assert "merge-1" in coordinator.applied_merge_ids
    assert not coordinator.can_start(2, 159)


def test_executor_snapshot_contains_tiny_ledgers():
    executor = make_executor_with_merged_lot()
    snapshot = executor.snapshot_recovery_state()
    assert snapshot["merged_exit_lots"][0]["lot_id"] == "tiny-1"
    assert snapshot["applied_tiny_merge_ids"] == ["merge-1"]
```

还需测试 ENTRY_ACTIVE、TP_ACTIVE、DUAL_EXIT、MERGE_CANCELLING 和 RECONCILE 的 round-trip；UNKNOWN 或重复 merge 账目必须 BLOCKED。

- [ ] **Step 2: 确认恢复字段尚不存在**

Run: `python -m pytest tests/tiny_recovery_regression.py -q`  
Expected: FAIL。

- [ ] **Step 3: 实现快照与严格校验**

Coordinator：

```python
def snapshot(self):
    return {
        "state": self.state.value,
        "cycle_id": self.cycle_id,
        "generation": self.generation,
        "not_before_generation": self.not_before_generation,
        "cooldown_until": self.cooldown_until,
        "applied_merge_ids": sorted(self.applied_merge_ids),
    }


def restore(self, data):
    self.state = TinyState(data.get("state", "WAIT_L1"))
    self.cycle_id = data.get("cycle_id")
    self.generation = int(data.get("generation", 0))
    self.not_before_generation = int(data.get("not_before_generation", self.generation))
    self.cooldown_until = float(data.get("cooldown_until", 0))
    self.applied_merge_ids = set(data.get("applied_merge_ids", []))
```

Recovery 校验要求：state 合法、generation 非负、cooldown 有限、merge_id 唯一；Executor tiny_runtime 的 cycle 与配置一致；虚拟 lot 数量非负且 entry/exit/remaining 守恒。原子保存失败继续走现有 BLOCKED，不写半份 Tiny 状态。

- [ ] **Step 4: 增加 Condor 小体积遥测**

```python
info.update({
    "tiny_enabled": self.config.tiny_enabled,
    "tiny_state": self._tiny_coordinator.state.value,
    "tiny_cycle_id": self._tiny_coordinator.cycle_id,
    "tiny_l1_generation": self._tiny_coordinator.generation,
    "tiny_cooldown_remaining": max(
        self._tiny_coordinator.cooldown_until - self.market_data_provider.time(), 0
    ),
    "tiny_merge_pending": self._tiny_coordinator.state == TinyState.MERGE_CANCELLING,
    "tiny_last_error": self._tiny_coordinator.last_error,
})
```

L1 `custom_info` 发布合并 Tiny 剩余数量和 cycle IDs。不得包含 API 密钥或完整订单历史。

- [ ] **Step 5: 回归并提交**

Run: `python -m pytest tests/tiny_recovery_regression.py tests/executor_recovery_store_regression.py tests/recovery_coordinator_regression.py -q`  
Expected: PASS。

```bash
git add hummingbot/strategy_v2/controllers/executor_recovery.py \
  hummingbot/strategy_v2/executors/position_executor/recovery.py \
  controllers/generic/pmm_mister_loss_exit.py controllers/generic/pmm_mister_tiny.py \
  tests/tiny_recovery_regression.py
git commit -m "feat: recover Tiny state without duplicate merges"
```

### Task 8: 全量验收、Paper Trade 与部署边界

**Files:**
- Modify: `tests/tiny_executor_regression.py`
- Modify: `tests/tiny_merge_regression.py`
- Modify: `tests/tiny_recovery_regression.py`
- Modify: `controllers/generic/pmm_mister_loss_exit.example.yml`
- Modify: `README.md`
- Test: `tests/paper_tiny_cycle_regression.py`

**Interfaces:**
- Consumes: Tasks 1–7 的全部公开接口。
- Produces: 默认禁用的配置示例、Paper 验收场景和运维说明；不产生实盘启用授权。

- [ ] **Step 1: 写 Paper 端到端场景**

```python
def test_paper_tiny_buy_tp_waits_for_next_l1():
    scenario = PaperTinyScenario(tiny_side="BUY", tiny_tp_fill=True)
    scenario.run_until_tp_closed()
    assert scenario.controller._tiny_coordinator.state == TinyState.TP_WAIT_REFRESH
    assert scenario.new_tiny_entry_count == 0
    scenario.refresh_l1(before_cooldown=True)
    assert scenario.new_tiny_entry_count == 0
    scenario.refresh_l1(after_cooldown=True)
    assert scenario.new_tiny_entry_count == 2


def test_paper_merge_preserves_l1_price_and_order_conservation():
    scenario = PaperTinyScenario(
        tiny_side="BUY", parent_l1_filled=True, tiny_tp_outside_l1=True,
        tiny_entry_fill="0.04", l1_entry_fill="0.8",
    )
    scenario.run_through_merge()
    assert scenario.merged_tp.price == scenario.original_l1_tp_price
    assert scenario.total_open_exit_amount == Decimal("0.84")
    assert scenario.tiny_tp_order is None
```

Paper 场景必须另测 SELL 镜像、TP 范围内保留、父 L1 未成交不合并、DUAL_EXIT、合并中重启和禁用 Tiny 的基线行为。

- [ ] **Step 2: 确认 Paper 测试在实现不完整时失败**

Run: `python -m pytest tests/paper_tiny_cycle_regression.py -q`  
Expected: 若缺少真实事件连接则 FAIL；不得通过 mock 掉被验收的 Coordinator 或 Executor 来伪造成功。

- [ ] **Step 3: 修复端到端连接并重跑全部策略测试**

Run:

```bash
python -m pytest tests -q --asyncio-mode=auto
python -m unittest discover -s tests -t tests -p '*.py'
```

Expected: 全部 PASS；不得把测试环境中的导入错误当作策略通过。既有故障场景可能打印 disk full 或端口错误，但退出码必须为 0。

- [ ] **Step 4: 更新示例和 README**

README 明确：

- Tiny 默认关闭；
- 参数与 L1 spread 的约束；
- 冷却与新 L1 双重门控；
- 合并价格不变及排队位置风险；
- 合并后继承 L1 风控；
- Paper 验证后才允许小资金实盘；
- 保留订单重启需同时核对 Tiny cycle、merge_id 和订单 ID。

示例保持：

```yaml
tiny_enabled: false
tiny_buy_spread: '0.001'
tiny_sell_spread: '0.001'
tiny_buy_amount_quote: '10'
tiny_sell_amount_quote: '10'
tiny_take_profit: '0.004'
tiny_cooldown_time: 300
tiny_order_type: LIMIT_MAKER
```

- [ ] **Step 5: 构建隔离镜像并验证，不启动实盘**

Run:

```bash
docker build --build-arg COMMIT=$(git rev-parse --short HEAD) \
  -t hummingbot/pmm-mister-loss-exit:v2.17.0-tiny-dev .
docker run --rm -v "$PWD/tests:/home/hummingbot/tests" \
  -w /home/hummingbot hummingbot/pmm-mister-loss-exit:v2.17.0-tiny-dev \
  python -m pytest tests -q
```

Expected: 镜像构建和测试均 exit 0。不得据此宣称 Paper 或实盘已验证。

- [ ] **Step 6: 提交验收代码并停止在实盘授权门前**

```bash
git add controllers/generic/pmm_mister_loss_exit.example.yml README.md tests
git commit -m "test: verify Tiny L1 lifecycle end to end"
git push origin feat/keep-open-orders-recovery
```

后续只有在用户明确提供并确认实盘 Tiny 参数后，才可启用 `tiny_enabled=true`；部署继续执行备份、开放订单基线、接管标记检查、保留订单重启和逐笔订单对照。

## Plan Self-Review Checklist

- [ ] Task 1 覆盖默认关闭、参数、spread 与元数据。
- [ ] Tasks 2–4 覆盖成对入场、DUAL_EXIT、跨代次保留和冷却。
- [ ] Tasks 5–6 覆盖方案 A 价格不变、部分成交、回退、幂等和统一风控。
- [ ] Task 7 覆盖旧恢复兼容、原子保存、重启和 Condor。
- [ ] Task 8 覆盖 Paper、全量回归、示例和实盘授权边界。
- [ ] 所有公开类、动作和方法名称在前后任务一致。
- [ ] 没有“稍后实现”、空错误处理或无验证的实盘启用步骤。
