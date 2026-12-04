# 当前项目状态

最近验证：2026-11-30（服务器 UTC）。以下是带时间戳的快照；执行新任务时必须重新验证运行状态、订单和部署文件。

## 仓库

- 远程仓库：`https://github.com/At-EC/HummingBirds.git`
- 当前功能分支：`feat/keep-open-orders-recovery`
- 最近验证的策略修复提交：`3eabe6b diagnose Tiny cycle mismatch context`
- 近期恢复提交：`8d73efb`（TP 快照去重）、`26d24da`（完成退出释放锁）
- Condor 状态发布提交：`12d05cd feat: publish recovery state to Condor`
- Condor API 服务器本地提交：`2ee1a45 fix: surface blocked order recovery in bot status`（未宣称已推送其上游仓库）
- Draft PR：`https://github.com/At-EC/HummingBirds/pull/1`
- 本地开发目录：`recovery-worktree`
- 服务器开发目录：`/root/recovery-live`

## 实盘环境快照

- SSH 主机：`root@103.193.150.25`；使用本地既有密钥和 `known_hosts`，秘密不进入仓库。
- Bot 容器：`bot_20261126161333-20261126-161343`
- 运行镜像：`hummingbot/pmm-mister-loss-exit:v2.17.0-no-budget-direction-35d5e81`（2026-12-04 04:26 UTC 起；增加退出记录交易所终态清理，不包含 Tiny）。
- Controller：`pmm_mister_loss_exit`
- Controller 配置 ID：`pmm_mister_loss_exit_sample`
- Connector / 交易对：Binance 现货，`ZEC-USDT`
- 恢复记录：容器内 `data/pmm_mister_loss_exit/runtime/pmm_mister_loss_exit_sample.json`
- 实例数据宿主机目录：`/root/hummingbot-api/bots/instances/bot_20261126161333-20261126-161343/data`
- 2026-11-30 11:29 UTC 实盘 Tiny 已出现首批真实成交：配置 true，每侧目标 20 USDT、spread 0.0012、TP 0.0028、冷却 60 秒、LIMIT。Tiny BUY 原数量 0.025 ZEC，实际部分成交 0.008 后撤单；实际 SELL TP 0.007 ZEC、价格 775.68，经 Binance 直查为 FILLED。Tiny SELL 入场未成交并结束。
- 12:50 UTC 的 close-only 退休问题已由 `fd36d94` 修复并部署。13:36 UTC 实盘发生真实合并：原父 TP 0.132 ZEC、价格 774.05 撤销，Tiny TP 0.007 ZEC、价格 775.68 撤销，新合并 TP 0.139 ZEC、价格仍为 774.05 且 OPEN。源 Tiny merge_finalized=true，父已应用同一 merge ID；当前无 ERROR/恢复 BLOCK。协调器随后已记录 applied_merge_ids 并进入新 cycle；实际订单完成与状态落盘均已观察到。
- close-only 修复部署的 141 笔基线中 138 笔保留：1 笔预算远 TP 撤销、2 笔普通非接管刷新；另有 9 笔新增，对照时共 147 笔开放订单。没有停止链路撤单。
- 14:15 UTC 曾出现一次过渡态 cycle BLOCK；当前磁盘快照经生产校验为 VALID。`3eabe6b` 仅增强错误诊断并于 14:35 UTC 保留订单重启，当前 ERROR=0、恢复 BLOCK=0。128 笔基线全部保留，另有 7 笔新增。当前新 cycle `9b32d376…` 为 ENTRY_ACTIVE，Tiny BUY `0.026 ZEC @ 747.47` 经 Binance 直查为 OPEN、尚未成交。
- `scripts/condor_recreate.py` 的健康检查会识别当前启动周期内的 Order/Executor recovery blocked，并忽略旧启动周期的历史错误。
- 2026-11-30 16:35 UTC 手动停止后的恢复快照：两个重复的新实例 `bot_20261130160116-20261130-160126`、`bot_20261130160658-20261130-160730` 已停止；原 Bot 已从归档恢复并使用 `3eabe6b` 镜像运行。首次恢复因 1 笔未登记的历史 BUY 开放单进入 BLOCK，恢复引导在 125 笔开放订单中新增 1 条接管记录，随后保留订单重建成功。当前启动周期文件日志 422 行、恢复 BLOCK=0；16:35 UTC 交易所快照为 135 笔非终态订单（120 SELL OPEN、1 SELL PARTIALLY_FILLED、14 BUY OPEN），原缺失 BUY 仍为 OPEN。
- 用户在本次恢复后手动设置 `tiny_enabled: false`，明确要求不要再打开；后续维护必须保持关闭，不得因归档或旧记录中的 true 而重新启用。配置修改是否已被运行进程热加载未单独验证，不为切换 Tiny 擅自重启。恢复启动期间出现多笔历史/恢复订单成交回报和 Binance `-2010` 余额不足错误，不能把全部回报视为本次新盈利。
- 2026-11-30 16:49 UTC 已按用户要求回退到 Tiny 前稳定镜像 `v2.17.0-recovery-legacy-cleanup`。实际运行类没有 `tiny_enabled` 字段，配置中的 8 个 `tiny_*` 顶层字段已备份后移除。回退前 98 笔非终态订单按 ID 全部保留，缺失 0；对照时共 114 笔，新增 16；当前启动周期恢复 BLOCK=0。备份与订单快照在 `/root/condor-backups/pre-tiny-rollback/20261130T164846Z/`。当前仍有 Binance `-2010` 余额不足日志，回退不等于解决资金占用。
- 2026-12-01 10:27 UTC 已恢复 4 笔错误撤销的 BUY TP：0.070@717.23、0.140@717.37、0.070@721.53、0.133@758.59（ZEC）。4 笔均为新客户端订单 ID、Binance OPEN、零成交，原 Executor 映射和 adopted=true 持续存在，当前启动 BLOCK=0。`28e6df6` 修复已成交入场仍重复检查预算的问题；hotfix 120 项、主分支 405 项测试通过。其他已关闭或无法对应的 TP 未恢复。
- 2026-12-01 12:20 UTC 买单只读检查：Bot running、恢复 BLOCK=0、Binance 实际 23 BUY OPEN、60 SELL OPEN、1 SELL 部分成交；可用 USDT 7142，价格约 851.80。最高 BUY 836.73 为 sell_0 的 TP，不是入场单；最近新 BUY 为 11:35 UTC。L1 预期 TP 856.72 与已有 SELL 858.86 相距 0.2498%，小于 0.3% 容差，确认被过滤；L2 不被该距离过滤，其他实时档位原因未单独确认，不猜测。
- 2026-12-01 12:30 UTC 卖单检查：两笔老 SELL 854.58×0.059、855.24×0.060 在 12:20:19 已 FILLED，说明撤销过程中已按原限价成交，不是撤单转市价。no-budget 并未完全停止新 TP：12:28:58 仍创建 SELL 851.30×0.119。快照时可用 ZEC 仅 0.019918，其他 SELL/TP 仍有 -2010 失败；开放订单为 26 BUY、62 SELL。
- 2026-12-04 02:16 UTC 修复 loss exit 重复快照后恢复挂单：TP/close/loss_exit_orders 不再重复序列化同一订单。44 笔基线全部保留，当前恢复 BLOCK=0，02:16:34 已重新创建多笔 BUY/SELL；hotfix 123 项、主分支 408 项测试通过。
- 2026-12-04 04:26 UTC 增加退出记录交易所终态核对：已 FILLED 的 active_order_id 不再永久阻塞，UNKNOWN 或仍有开放退出/锁/对账要求继续保护。目标旧记录已清除，当前 BLOCK=0、unfinished 警告=0，新 BUY/SELL 已恢复；hotfix 124 项、主分支 409 项测试通过。

## 2026-11-28 恢复与 Condor 状态修复

- TP 完成时的重复快照已通过 `8d73efb` 修复：TP 与 close 为同一订单时只序列化一次。
- 遥测部署后稳定复现 `multiple loss exit locks found`。实测磁盘有 5 条 COMPLETED、0 条锁；恢复过程把这些历史已完成记录重新变成锁。
- `26d24da` 将调度锁限制为 ACTIVATING / ACTIVE；COMPLETED 不再重新持锁。新增恢复回归先失败后通过。
- `pmm_mister_loss_exit.get_custom_info()` 发布 `recovery_state` 和 `recovery_blocked`；Condor API 在任一 Controller 阻断时返回 `status=error`，正常 READY 时保持 running。现有前端对 error 显示红色，无需修改前端。
- 已在实际 Condor API 验证阻断时返回 error / true，修复后返回 running / false。没有可控制的已打开浏览器标签，因此未声称做过视觉截图验证。
- 多锁修复前 152 笔订单中 150 笔保留，2 笔普通订单由策略刷新撤销，部署后快照新增 4 笔。175 条接管记录在最终重建前全部有保护标记。
- Condor API 相关测试（含状态推送、停止与归档）在 asyncio auto 模式下 76 项通过。
- 配置和容器备份位于 `/root/condor-backups/recreated-bots/`，旧记录清理部署使用 `before-legacy-cleanup` 文件，旧 JSON 另有 `loss-exit-legacy.before-cleanup.json` 备份。
- `784ef79` 只清理被主恢复记录证明为 COMPLETED / TERMINATED、无锁、无活动退出单且无需对账的旧文件；其他记录继续保留并告警。最新启动后旧 JSON 文件数为 0，不再出现 Unfinished loss exit record 警告。
- 旧记录清理部署的 153 笔订单全部保留，新增 5 笔；完整策略 pytest 回归 45 项通过。

## 最近确认的实盘配置

- `no_budget_tp_cancel_distance_pct: '0.1'`（2026-12-01 只读确认）：预算不足时允许撤销距离超过 10% 的最远开放 TP。
- `no_budget_retry_seconds: 60`
- 自 2026-12-01 09:45 UTC 部署 `daecf16` 起，预算暂停、成交恢复、新入场和远 TP 候选均按方向隔离：BUY/USDT 不足只影响 BUY 单及 BUY TP，SELL/ZEC 不足只影响 SELL 单及 SELL TP；无方向旧调用保留兼容。hotfix 全文件 119 项通过，主分支合并后 404 项通过。
- 本次部署前 100 笔基线订单全部保留，缺失 0；对照时 101 笔、新增 1，当前恢复 BLOCK=0。备份与快照位于 `/root/condor-backups/no-budget-direction/20261201T094538Z/`。当前启动周期尚无自然方向化远 TP 撤销事件，继续观察真实预算场景。
- 2026-12-01 loss exit 只读检查：`trigger_pct=0.2`、激活持续 3600 秒、冷却 1800 秒、offset 0.001；当前无活跃锁。最大浮亏优先和单退出锁是设计行为，激活刻意不被 no-budget 暂停阻止。`f64317a` 已修复平仓失败方向：open_order 使用 config.side，TP/close/loss_exit 使用 close_order_side；hotfix 123 项、主分支 408 项测试通过。部署前后均为 101 笔订单，缺失 0，4 笔恢复 TP 保持 OPEN。
- `HBOT_SKIP_ORDER_CANCELLATION_ON_SHUTDOWN=true`
- 2026-11-29 只读配置快照：BUY/SELL 均为 2 档，spreads 为 `[0.0028, 0.0086]`，金额权重均为 `[2, 1]`；`total_amount_quote=17000`、`portfolio_allocation=0.018`、`min_order_amount_quote=5`、`tp_order_distance_tolerance_pct=0.003`、`max_active_executors_by_level=200`。
- 增加档位只需扩展 spreads 和对应 amounts_pct，无需改代码。金额权重在全部 BUY/SELL 档位之间统一归一化；更多档位会降低单档金额并增加订单、恢复和 API 压力。`max_active_executors_by_level` 是每档限制，不是 Bot 总订单上限。

这些是最近确认值，不是不可变默认值。修改前先读取实际配置。

## 恢复能力与验证

- RecoveryStore、Binance 快照适配器、Executor 恢复、READY/BLOCKED 门控和 `hbot stop --keep-open-orders` 已实现。
- `scripts/condor_bootstrap_recovery.py` 为既有开放订单建立接管记录，并给历史 `adopted-*` 记录补写 `recovery_adopted=True`。
- 修复提交 `9a33867` 的相关完整回归为 71 项通过。
- 2026-11-28 15:41:52 UTC 使用 SIGKILL + `docker start` 重启，165 条接管记录在重启前全部有保护标记。
- 重启前开放订单快照为 139 笔；重启后快照为 146 笔。137 笔基线订单仍在，2 笔被撤销，9 笔新增。
- 被撤销的 2 笔是上次恢复后策略新建的普通订单，不是接管订单；它们在启动后被正常策略刷新撤销。137 笔接管旧订单均保留并重新加载。
- 最近启动日志未发现 `Order recovery blocked` 或 `Executor recovery blocked`。

## 重要限制与待确认事项

- “停止和启动不撤单”不等于“启动后策略永不撤单”。普通恢复订单仍可能按刷新和 effectivization 规则撤单。
- 历史上早期恢复曾发生旧订单撤销；不能将此前尝试描述为全部保留成功。
- 接管订单只监控，不自动生成新 TP；普通订单继续原策略生命周期。
- 当前恢复首版只支持 Binance 现货和本 Controller，不支持跨实例订单去重。
- 当前状态文件不保存实时订单清单。需要订单信息时重新查询交易所并保存带时间戳的本地快照。
- 服务器开发目录有既存修改，不得直接整目录覆盖或用 `git reset --hard` 清理。
- L1 Tiny、Paper 恢复、合并时序和双向真实连接器集成均通过审查。最新代码/部署提交 `fd36d94`；实盘 Tiny 已由用户自行设置并确认重启启用，首批真实成交已记录。
- 最终部署镜像为 `hummingbot/pmm-mister-loss-exit:v2.17.0-tiny-cycle-handoff-3eabe6b`，主会话显式全部测试文件复验 399 passed、6 条既有弃用警告。Paper 必须使用 LIMIT；无 TP、Tiny 关闭和非 Paper 配置保持兼容。
- 公共行情 Paper 已验证 Tiny 成交、撤单终态、TP、冷却与重建；v4 连续两次 SIGKILL 均恢复原 cycle/Executor 并只续挂一个正确 LIMIT TP。
- `tests/paper_controlled_merge_regression.py` 使用真实 PaperTradeExchange、CompositeOrderBook 和原生事件，全程 READY，BUY 与 SELL 两侧均完成 Prepare/Merge/Finalize；父 TP 价格不变，数量、虚拟 lot、entry quote 和非零费用守恒，无额外 Tiny 入场对。
- 可控集成还修复了 Merge 前 persist 的父收据误报。`fd36d94` 支持真实 close-only 已完成记录；合并后下一轮的 BUY/SELL 真实连接器测试也已通过。`3eabe6b` 只增强周期错误诊断，包含 executor ID 和各 cycle 字段，不改变校验行为。
- Paper v8 的自然合并观察未出现，但实盘合并已另行直接确认；这些是不同环境证据。v1-v8 最终全部停止，所有 Paper 日志和数据卷保留。
- Paper 恢复设计与计划位于 `docs/superpowers/specs/2026-11-29-paper-order-recovery-design.md`、`docs/superpowers/plans/2026-11-29-paper-order-recovery.md`。PR #1 继续保持 Draft；实盘 Tiny 已由用户自行配置并确认重启，后续参数调整仍需确认资金与回撤限制。

## 常用入口

- 部署与故障排查：根目录 `README.md`
- 策略设计：`docs/superpowers/specs/2026-11-25-pmm-mister-loss-exit-design.md`
- Tiny 设计：`docs/superpowers/specs/2026-11-29-pmm-mister-tiny-l1-design.md`
- Tiny 实施计划：`docs/superpowers/plans/2026-11-29-pmm-mister-tiny-l1.md`
- 保留订单重建：`scripts/condor_recreate.py`
- 接管引导：`scripts/condor_bootstrap_recovery.py`
- 只读恢复诊断：`scripts/condor_recovery_check.py`
- 临时 Condor 登录：`condor_login.py` / `condor_login.cmd`
