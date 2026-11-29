# PMM Mister L1 Tiny 子做市周期设计

日期：2026-11-29  
状态：设计已确认，等待书面规格审核

## 1. 背景与目标

当前 `pmm_mister_loss_exit` 已有多档 BUY/SELL spread，其中 L1（`buy_0` / `sell_0`）开口最小，L2 次之。每档使用独立金额、普通 TP、冷却、刷新和 effectivization 规则。

本设计在 L1 敞口内部增加一对独立的 Tiny BUY / Tiny SELL：

- Tiny 入场单跟随 L1 创建和取消；
- 任意一侧实际成交后，撤销两侧剩余入场数量，为实际成交创建 Tiny TP；
- Tiny TP 可跨越 L1 代次保留；
- Tiny TP 成交后不立即重新入场，等待下一次 L1 代次和 Tiny 冷却；
- 对应 L1 已成交且 Tiny TP 超出新 L1 范围时，将 Tiny TP 剩余数量并入 L1 TP；
- 合并只增加数量，L1 TP 价格不变；
- 合并后 Tiny 完全继承 L1 TP 生命周期。

Tiny 是附加子做市周期，不是第三档普通 spread，不保证盈利或减少总亏损。

## 2. 已确认的架构选择

比较过三种架构：

1. **Controller 统一协调并复用 PositionExecutor（已选）**：复用下单、成交、预算、TP、风控和恢复，新增 TinyCoordinator 管理跨 Executor 状态。
2. 新建独立 TinyExecutor：隔离更强，但会重复实现 PositionExecutor 和恢复能力，范围过大。
3. 把 Tiny 伪装成额外 spread level：无法自然支持成对撤单、TP 跨代次和合并，不采用。

最终结构：

```text
PMMisterLossExit Controller
├── 标准 L1 / L2 PositionExecutors
├── Tiny BUY PositionExecutor
├── Tiny SELL PositionExecutor
└── TinyCoordinator
    ├── L1 代次跟踪
    ├── Tiny 状态机与冷却
    ├── 成对入场撤单
    ├── Tiny TP 保留与合并判断
    ├── 虚拟盈亏账目
    └── 恢复与对账状态
```

TinyCoordinator 不直接调用交易所。订单通过 Controller 动作、Orchestrator 和 PositionExecutor 完成。

## 3. 配置参数与校验

建议新增：

| 参数 | 示例 | 含义 |
|---|---|---|
| `tiny_enabled` | `false` | 独立开关，默认关闭 |
| `tiny_buy_spread` | `0.001` | Tiny BUY 相对参考价的距离 |
| `tiny_sell_spread` | `0.001` | Tiny SELL 相对参考价的距离 |
| `tiny_buy_amount_quote` | `10` | Tiny BUY 预算 |
| `tiny_sell_amount_quote` | `10` | Tiny SELL 预算 |
| `tiny_take_profit` | `0.004` | Tiny 独立 TP 百分比 |
| `tiny_cooldown_time` | `300` | 实际成交周期结束后的冷却秒数 |
| `tiny_order_type` | `LIMIT_MAKER` | Tiny 入场与 TP 订单类型 |

校验规则：

- `0 < tiny_buy_spread < buy_spreads[0]`；
- `0 < tiny_sell_spread < sell_spreads[0]`；
- 金额、TP 为正数，冷却大于等于 0；
- tick size 和数量精度量化后，Tiny 价格仍须严格位于 L1 内部；
- Tiny 金额低于 `min_order_amount_quote` 时只跳过 Tiny，不影响 L1；
- `tiny_enabled=false` 时现有策略行为完全不变。

价格关系：

```text
L1 BUY 价格 < Tiny BUY 价格 < 参考价
参考价 < Tiny SELL 价格 < L1 SELL 价格
```

Tiny Executor 使用 `take_profit=tiny_take_profit`、`time_limit=None`、无独立 loss exit。合并前的 Tiny TP 不继承 L1 effectivization；合并后完全继承 L1 全部生命周期。

## 4. L1 代次和订单元数据

每次标准 L1 报价批次生成共享的 `l1_generation`，并分别记录 BUY/SELL 两侧当前 Executor：

```text
l1_generation
l1_buy_executor_id / l1_sell_executor_id
l1_buy_price / l1_sell_price
```

同一报价批次的 L1 BUY/SELL 共享 generation。若只有一侧 L1 刷新，只更新该侧 Executor ID 并跟随取消该侧未成交 Tiny 入场单；另一侧 Tiny 不因此强制取消。新 Tiny 周期开始前必须取得当前两侧有效 L1 报价。

Tiny Executor 配置附加不可变元数据：

```text
tiny_managed = true
tiny_cycle_id
tiny_parent_l1_executor_id
tiny_l1_generation
tiny_side
```

元数据进入 Executor 配置、恢复快照和 `custom_info`，用于识别、恢复、幂等和 Condor 展示。

同一批创建先 L1 后 Tiny。L1 刷新时 Tiny 未成交入场单跟随取消，Tiny 异常不得阻止 L1 刷新。这里的“同时”指同一控制周期，不假设交易所支持原子批量操作。

## 5. Tiny 状态机

| 状态 | 含义 |
|---|---|
| `WAIT_L1` | 等待下一次 L1 创建或刷新 |
| `ENTRY_ACTIVE` | Tiny BUY / SELL 入场单开放 |
| `ENTRY_CLOSING` | 任意一侧成交，正在撤销两侧剩余入场单 |
| `TP_ACTIVE` | 单侧 Tiny 仓位具有独立 TP |
| `DUAL_EXIT` | 撤单竞态导致两侧都成交，分别退出 |
| `TP_WAIT_REFRESH` | Tiny TP 已成交，等待新 L1 代次 |
| `MERGE_CANCELLING` | 正在撤销 Tiny TP，准备合并 |
| `MERGED` | Tiny 剩余数量已并入 L1 TP |
| `RECONCILE` | 订单状态不确定，禁止新 Tiny |

### 5.1 新周期入场

只有满足以下条件才创建新一对 Tiny 入场单：

- Tiny 功能启用；
- 没有未完成 Tiny TP 或合并流程；
- 已来到新的 L1 代次；
- 若上一周期有实际成交，冷却已结束；
- 预算、最低金额和风险检查允许。

普通 L1 刷新导致未成交 Tiny 撤单重挂时立即跟随，不启用 Tiny 冷却。

### 5.2 首次成交与成对撤单

任一 Tiny 入场单出现部分或全部成交后，Coordinator 向两侧发送 `FinishTinyEntryAction`。

该动作：

- 禁止继续补充剩余入场数量；
- 撤销剩余入场单；
- 保留实际成交记录；
- 撤单确认后，为实际成交数量创建 Tiny TP；
- 不使用市价单平仓。

例如 Tiny BUY 只成交 40%，只为这 40% 创建 SELL TP，剩余 60% 不再补挂。

若另一侧完全未成交，该 Executor 结束且不生成 TP。若撤单期间另一侧也成交，进入 `DUAL_EXIT`：两侧分别根据实际成交创建 TP，不新建 Tiny 入场，直到两侧全部退出。

### 5.3 Tiny TP 完成与冷却

Tiny TP 全部成交后进入 `TP_WAIT_REFRESH`，记录周期结束时间，不立即重新入场。

只有以下实际成交周期结束事件启动冷却：

- Tiny TP 全部成交；
- Tiny 成功合并进 L1 TP；
- `DUAL_EXIT` 全部退出。

重新入场需同时满足：

```text
已经来到新的 L1 代次
并且
当前时间 >= 周期结束时间 + tiny_cooldown_time
```

## 6. L1 刷新时的 Tiny TP 保留矩阵

使用新 L1 代次量化后的实际范围：

```text
[L1 BUY 价格, L1 SELL 价格]
```

| 对应 L1 是否成交 | Tiny TP 是否在新 L1 范围内 | 处理 |
|---|---|---|
| 否 | 是 | 保留 Tiny TP，不创建 Tiny 入场 |
| 否 | 否 | 保留独立 Tiny TP，不合并、不创建 Tiny 入场 |
| 是 | 是 | 保留 Tiny TP，不创建 Tiny 入场 |
| 是 | 否 | 进入方案 A 合并流程 |
| 任意 | TP 已全部成交 | 无 TP 可处理，等待新周期 |
| 任意 | TP 状态 UNKNOWN | 进入 RECONCILE，不撤单、不合并 |

“超出 L1 范围”本身不是合并理由。只有对应 L1 已成交才允许合并。这里的“对应 L1”严格指 Tiny 实际入场方向绑定的父 L1：Tiny BUY 产生的 SELL TP 只对应父 L1 BUY 的 SELL TP；Tiny SELL 产生的 BUY TP 只对应父 L1 SELL 的 BUY TP。DUAL_EXIT 中两张 Tiny TP 分别按各自父 L1 独立判断。

L1 成交时只记录其 TP Executor、价格和状态，不立即合并；合并判断在新 L1 代次到来时执行。

## 7. 方案 A：价格不变的 TP 合并

### 7.1 基本原则

```text
合并后数量 = L1 当前剩余退出数量 + Tiny 当前剩余退出数量
合并后价格 = L1 原 TP 价格
```

Tiny 不再按自己的 Tiny TP 价格退出，其实际盈亏按合并后的真实成交计算。L1 定价完全不变，Tiny 可能获得高于或低于原 Tiny TP 目标的收益，也可能亏损。

### 7.2 原始 L1 TP 优先

L1 成交后先按现有逻辑为 L1 自己的实际持仓创建正常 TP。Tiny 处理不得阻止或延迟这张原始 L1 TP。

### 7.3 显式合并动作链

#### `PrepareTinyMergeAction`

发送给 Tiny Executor：

- 标记指定 `tiny_cycle_id` 正在合并；
- 撤销 Tiny TP；
- 对账撤单期间成交；
- 不再自行重挂 Tiny TP。

完成后发布：

```text
tiny_merge_ready
tiny_merge_remaining_amount
tiny_merge_cost_basis
tiny_merge_fill_checkpoint
```

#### `MergeTinyPositionAction`

发送给 L1 Executor，包含：

```text
tiny_cycle_id
tiny_source_executor_id
tiny_remaining_amount
tiny_cost_basis
预期 L1 TP 订单 ID 与价格
```

L1 Executor 验证后重新计算自身当前剩余数量，将 Tiny 剩余数量加入退出仓位，按原价格撤单重挂，并保存 Tiny 虚拟成本与唯一合并记录。

#### `FinalizeTinyMergeAction`

新合并 L1 TP 确认创建后：

- Tiny Executor 将仓位所有权转给 L1；
- Tiny Executor 结束但不额外生成 POSITION_HOLD；
- Coordinator 标记 MERGED；
- 启动 Tiny 冷却。

### 7.4 部分成交与撤单期间成交

```text
Tiny 剩余 = Tiny TP 原始数量 - 撤单前累计成交 - 撤单期间新增成交
L1 剩余 = L1 TP 原始数量 - L1 TP 累计成交
```

不得使用原始数量覆盖剩余数量。Tiny TP 撤单期间全部成交则不合并；L1 TP 已全部成交则无法合并，Tiny 剩余数量按原 Tiny TP 价格恢复独立 TP，不使用市价单强平。

### 7.5 合并后的统一生命周期

L1 Executor 的退出数量包含自身和所有已合并 Tiny 剩余数量。后续统一处理：

- L1 TP 刷新；
- effectivization；
- loss exit；
- 手动停止；
- 全局 TP/SL；
- POSITION_HOLD；
- 重启恢复。

合并后不再创建独立 Tiny TP。

## 8. 虚拟仓位与盈亏

合并后交易所只有一张 L1 TP，但内部保留 L1 与每个 Tiny 来源各自的虚拟仓位。多次合并时按当前所有虚拟仓位的剩余数量分别记录，不能覆盖之前的 Tiny 来源。

合并 TP 部分成交时，按成交前当前各虚拟仓位的剩余数量比例分配成交量和手续费；每次分配后同步扣减对应剩余数量。Tiny 盈亏：

```text
Tiny 实际退出收入 - Tiny 实际入场成本 - 分摊手续费
```

L1 绩效不包含 Tiny 的成本和收益。全局账户持仓和风险仍包含所有实际 Tiny 暴露。

## 9. 与现有 PMM level 的隔离

Tiny：

- 不计入 L1 的 `active_not_trading`；
- 不占用 L1/L2 的 `max_active_executors_by_level`；
- 不触发 L1 普通 refresh 或 effectivization；
- Tiny TP 不参与普通 `tp_order_distance_tolerance_pct` 过滤；
- 普通 TP 不参与 Tiny 范围判断；
- 不修改 L2 报价和 TP。

Tiny 预算低于 L1 优先级。预算不足优先跳过 Tiny 新入场；已有 Tiny TP 不因此被撤销。Tiny 异常不得阻止 L1 自己创建正常 TP，但现有全局恢复安全门控仍可阻止所有新入场。

## 10. 异常处理与幂等

唯一合并标识：

```text
merge_id = tiny_cycle_id + tiny_source_executor_id + parent_l1_generation
```

同一 merge_id 只能应用一次。

- Tiny TP 撤单 UNKNOWN：不发送合并动作，进入 RECONCILE，L1 TP 保持工作。
- L1 TP 合并前已全部成交：Tiny 按原 TP 价格恢复独立退出。
- 合并重挂失败：保留两套虚拟账目，不创建新 Tiny，先对账再恢复，禁止盲目重复数量。
- Tiny 剩余为粉尘：不强行合并，不影响 L1 自己退出，记录粉尘仓位。
- 双侧入场均成交：进入 DUAL_EXIT，分别退出，不忽略任何实际成交。

必须始终满足：

```text
原始实际成交数量 = 已退出数量 + 当前剩余数量
```

禁止 Tiny TP 与包含同一数量的合并 L1 TP 同时开放。

## 11. 重启恢复

`ExecutorRecoveryStore` 增加可选 `tiny_state`，旧文件没有该字段时按未启用处理。保存：

- Tiny 状态、cycle_id、L1 executor_id 和 generation；
- 冷却结束时间；
- 入场单和 TP 订单 ID；
- 合并进度和 merge_id；
- Tiny 成本、剩余数量和已分摊盈亏；
- L1 TP 中的 Tiny 虚拟仓位。

恢复顺序：

1. 验证主恢复文件；
2. 查询交易所订单；
3. 恢复标准 Executor；
4. 恢复 Tiny Executor；
5. 重建 Coordinator 与合并账目；
6. 检查 merge_id 防止重复合并；
7. 全部一致后进入 READY。

UNKNOWN、缺失、重复数量或未跟踪订单保持 BLOCKED，不创建新 L1/Tiny 入场，不擅自撤销开放订单。现有保留订单停止和接管流程必须覆盖 Tiny 关系。

## 12. Condor 可观测性

Controller 增加：

```text
tiny_enabled / tiny_state / tiny_cycle_id / tiny_l1_generation
tiny_open_entry_order_ids / tiny_open_tp_order_ids
tiny_remaining_amount / tiny_cooldown_remaining
tiny_merge_pending / tiny_last_error
```

L1 Executor 增加：

```text
merged_tiny_remaining_amount / merged_tiny_cycle_ids
```

不传输完整订单历史，继续复用 recovery_state / recovery_blocked 和 Condor error 状态。

## 13. 测试与验收

### 13.1 配置与报价

- Tiny 默认关闭时现有回归不变；
- spread 等于或大于 L1 时拒绝；
- 量化后越过 L1 时只跳过 Tiny；
- 最低金额不足只影响 Tiny。

### 13.2 入场、退出和冷却

- BUY/SELL 部分与全部成交；
- 首次成交后两侧剩余入场撤销；
- 双侧撤单期间均成交的 DUAL_EXIT；
- Tiny TP 成交后等待新 L1；
- 普通 L1 刷新不启动冷却；
- 实际成交周期后冷却与新 L1 双重门控。

### 13.3 保留和合并

覆盖第 6 节完整矩阵，并验证：

- L1/Tiny 均已部分成交；
- 撤单期间 Tiny 全部成交；
- 合并前 L1 TP 全部成交；
- 合并价格不变；
- 重复动作不重复增加数量；
- 合并重挂失败恢复；
- 数量守恒和手续费分摊。

### 13.4 生命周期和恢复

- 合并后 effectivization、loss exit、POSITION_HOLD；
- 手动停止与全局风控；
- 每个 Tiny 状态下重启；
- 合并中途重启；
- 恢复后 Condor 状态正确。

### 13.5 上线顺序

1. 默认 `tiny_enabled=false`；
2. 完成现有和新增回归；
3. 独立 Paper Trade 验证多轮完整周期；
4. 重点验证部分成交、L1 刷新和重启；
5. 用户确认实盘 Tiny 参数；
6. 首次实盘使用很小 Tiny 金额，L1/L2 不变；
7. 继续走保留订单、接管和订单 ID 对照流程。

## 14. 实施范围与排除项

预计涉及：

- `controllers/generic/pmm_mister_loss_exit.py` 与新 TinyCoordinator；
- `hummingbot/strategy_v2/models/executor_actions.py`；
- `hummingbot/strategy_v2/executors/executor_orchestrator.py`；
- PositionExecutor 配置、运行逻辑与恢复；
- ExecutorRecoveryStore 的可选 Tiny 状态；
- Controller、Executor、恢复和 Paper Trade 回归。

不包含：

- 新建独立 TinyExecutor 类型；
- 修改 L2 行为；
- 按双方成本重新计算合并 TP 价格；
- Tiny 未成交入场重挂时使用额外冷却；
- 在 L1 未成交时仅因 TP 超出范围就合并；
- 未验证 Paper Trade 前直接启用实盘。
