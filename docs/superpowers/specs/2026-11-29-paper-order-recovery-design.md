# Paper 订单恢复适配器设计

日期：2026-11-29
状态：用于隔离 `binance_paper_trade` 验证，不改变真实 Binance 恢复语义

## 目标

让启用 `HBOT_SKIP_ORDER_CANCELLATION_ON_SHUTDOWN=true` 的 Paper 实例在进程崩溃或保留订单停止后，能够根据持久化记录安全恢复 Executor 和 Tiny 周期。Paper 的挂单只存在于进程内存，进程消失后不能假装旧订单仍在；需要以取消加必要续挂的方式恢复策略状态。

成功标准：

1. 有开放 Tiny TP 时崩溃重启，恢复原 Tiny 周期并以相同 TP 规则续挂剩余数量，不创建一套额外 Tiny 周期。
2. 未成交的开放入场单可以重新挂出；已成交或部分成交的入场单不重复增加敞口。
3. 已成交 TP 正确进入完成和冷却流程；部分成交后消失的 TP 只续挂剩余数量。
4. 快照与 SQLite 事件不一致、缺少事件、出现未知成交或状态无法证明时，Controller BLOCK 且不创建新订单。
5. 真实 Binance 适配器、真实订单恢复和实盘配置完全不变。

## 方案比较

### 方案 A：只相信恢复 JSON

直接把 JSON 中的 OPEN/PARTIALLY_FILLED 订单视为进程消失后的 CANCELED。改动最少，但崩溃发生在成交与下一次快照之间时可能漏记成交，不满足安全要求。

### 方案 B：JSON 与 Paper SQLite 交叉核对（采用）

以恢复 JSON 提供 Executor、成本、费用、Tiny 历史和合并检查点，以当前 Bot 的 SQLite `OrderStatus` / `TradeFill` 证明订单最后状态和成交 ID 没有超出快照。只有两者一致才恢复；有未记录变化则 BLOCK。该方案复用现有账本，改动集中，能覆盖常见崩溃窗口。

### 方案 C：从 SQLite 完整重放所有订单和成交

可以重建更多事件细节，但需要重复实现费用、聚合成交、部分成交和虚拟仓位逻辑，复杂度和回归风险明显更高。本任务不采用。

## 组件与数据流

### PaperOrderRecoveryAdapter

新增 `hummingbot/connector/exchange/paper_trade/paper_order_recovery.py`，实现现有恢复协调器需要的 `fetch_order_snapshot(order_id)`。

初始化输入：

- 当前恢复 payload 中的 Executor 订单记录；恢复启动期间 store 不再写入，适配器构造时再次只读加载同一记录。
- 当前 Bot 的 `data/bot/meta.json` 中的 `db_path`。不得扫描目录后猜测数据库，也不得使用其他 Bot 的 SQLite。

适配器在一次只读 SQLite 连接中读取所有被恢复订单的状态事件和成交 ID。订单缺少 Created、存在未知事件、DB 成交 ID 集合与快照检查点不一致，或 DB 最终状态与快照状态不一致时抛出错误，由现有恢复协调器进入 BLOCK。

状态规则：

| 快照与 DB 一致的状态 | 进程重启后的恢复状态 |
| --- | --- |
| OPEN，DB 最后为 Created | CANCELED，原成交数量保持不变 |
| PARTIALLY_FILLED，DB 最后为 OrderFilled | CANCELED，保留已证明的部分成交 |
| FILLED，DB 最后为 Buy/SellOrderCompleted | FILLED |
| CANCELED，DB 最后为 OrderCancelled | CANCELED |
| FAILED 或任何无法由 DB 证明的组合 | BLOCK |

Paper 进程消失后没有仍开放的订单，因此适配器不提供交易所开放订单清单查询；恢复协调器跳过只适用于真实交易所的 unexpected-open-orders 检查。

### Controller 接入

`PMMisterLossExit` 的 adapter factory 在 `connector_name == "binance_paper_trade"` 时创建 Paper 适配器。真实 `binance` 仍创建现有 Binance 适配器；其他连接器继续报不支持。

只有现有恢复开关打开时才进入恢复流程。开关关闭仍是 DISABLED，本设计不改变该默认行为。

### Executor 的 Paper 续挂

恢复器增加仅限 Paper 的收尾规则：

- 未成交的 CANCELED 入场：清空已终止的 open tracked order，让原 Executor 在原配置价格重新挂单。
- 部分成交的 CANCELED 入场：保留订单和成交账本，不重新加入场；现有 Tiny Coordinator 检测实际成交并完成成对收尾。
- Tiny 的 CANCELED TP：把旧 TP 连同成交明细加入历史退出账本，清除当前 TP 引用并恢复 RUNNING；下一控制周期按现有 Tiny 目标重新创建 TP。
- Tiny TP 续挂数量使用现有 `amount_to_close`，即入场净成交减去所有历史 TP 成交，禁止按原始入场数量重复卖出或买回。
- 真实 Binance 和批量恢复中的 FILLED/CANCELED 语义不变；合并在途、对账标记和完整历史校验优先，不能被 Paper 续挂规则绕过。

## 错误处理与安全边界

- 所有 DB/JSON 读取、字段转换和状态核对错误均恢复为 BLOCK，不降级为全新周期。
- 不根据本地 Created 推测成交；DB 出现快照之外的 trade ID 必须 BLOCK。
- 不用市价单恢复 Paper 仓位，不强制修改 Tiny 终态标志。
- 恢复完成并 READY 前不创建新订单；沿用现有两阶段动作门控。
- 本适配器只用于模拟交易，不能证明真实交易所恢复，也不为实盘启用 Tiny。

## 测试与真实 Paper 验证

先写失败测试再实现：

1. OPEN、部分成交、FILLED、CANCELED 的适配器转换。
2. 缺少 Created、额外成交、状态冲突、错误数据库和未知事件的 BLOCK。
3. 未成交入场续挂、部分成交入场不重复增加、Tiny TP 原价格与剩余数量续挂。
4. 部分成交 TP 的历史费用和 base/quote 守恒；真实 Binance 恢复回归不变。
5. 从当前提交归档构建镜像并显式运行全部测试文件。

随后在独立 Paper 实例中使用真实公共行情：

1. 等待开放 Tiny TP，保存快照后 SIGKILL 并启动；确认同一 Tiny 周期恢复、旧 TP 不重复使用、只创建一个剩余数量正确的限价 TP。
2. 等待 TP 成交，确认冷却和新 L1 代次门控仍生效。
3. 等待或构造合法市场条件，使父 L1 已成交且 Tiny TP 超出新 L1 范围；确认两阶段合并、L1 TP 价格不变、只合并剩余数量且没有重复订单。
4. 若公共行情未自然触发合并，明确记录未验证，不用修改交易所状态或实盘订单制造假象。

完成后停止隔离实例并保留日志和数据卷，更新项目记忆与 Draft PR。
