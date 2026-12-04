# 操作与发现日志

本文件按时间追加。旧记录即使有结论被后续修正，也保留原文并新增更正。不得记录密码、私钥、API 密钥、JWT 或其他秘密值。

## 2026-11-25：确认 PMM Mister 现货亏损退出设计

- 用户目标：基于 PMM Mister 建立可在 Condor 运行的现货策略，释放长期未成交 TP 占用的库存和资金。
- 实际改动：形成 `pmm_mister_loss_exit` 设计和实现范围。
- 新发现：需要最大浮亏优先、单 Controller 串行退出、持续满足阈值后才能激活、冷却跟随直到退出；部分成交只处理剩余数量。
- 验证：设计交互确认；后续以自动化测试和部署验证为准。
- 提交与部署：见后续实现提交。
- 遗留问题：亏损退出会主动实现亏损，不承诺提高利润或减少总亏损。

## 2026-11-26：Condor 模板、预算保护与挂单距离控制

- 用户目标：让 Condor 识别新模板，并处理预算不足和同向 TP 淤积。
- 实际改动：注册 Controller 与示例配置；增加 `min_order_amount_quote`、`no_budget_retry_seconds`、`tp_order_distance_tolerance_pct` 和预算暂停行为。
- 新发现：直接启动独立容器不会自动注册 Condor 模板；无界面部署需要 `HEADLESS_MODE=true`；官方 `version-2.17.0` 标签曾返回 `dev-2.18.0`，因此 Dockerfile 固定已验证 digest。
- 验证：Controller、部署脚本和预算回归测试；Condor 页面可识别示例配置。
- 提交与部署：自定义 2.17.0 镜像和 Condor 注册脚本。
- 遗留问题：预算暂停不能阻塞亏损退出激活或退出 TP，否则撤掉原 TP 后可能无法继续退出。

## 2026-11-26：本地临时 Condor 登录工具

- 用户目标：不依赖 Telegram，通过 SSH 生成可重复使用的临时本地访问入口。
- 实际改动：增加 `condor_login.py` 和 Windows 启动器 `condor_login.cmd`，提供 24 小时会话和本地回环代理。
- 新发现：认证值不得出现在 URL、日志或磁盘；SSH 主机指纹必须校验；脚本只清理自己创建的隧道。
- 验证：登录工具单元测试和实际 Condor 页面访问。
- 提交与部署：本地工具及 `/root/condor-login` 独立副本。
- 遗留问题：临时会话过期后需重新运行，不是永久公网访问方案。

## 2026-11-27：调整 TP 距离过滤规则

- 用户目标：删除入口价格与任意开放 TP 的距离过滤，只保留预期 TP 的同向淤积检查。
- 实际改动：新 BUY 只比较未来 SELL TP 与已有 SELL TP；新 SELL 只比较未来 BUY TP 与已有 BUY TP；逐档位跳过，不影响其他档位。
- 新发现：旧入口过滤会过度限制新报价；已撤销或已完成的 TP 不参与过滤。
- 验证：相关回归与实盘检查。
- 提交与部署：更新自定义镜像和实盘 Bot。
- 遗留问题：开放 TP 判断以 Executor 当前自定义状态为依据，恢复流程必须保留这些状态。

## 2026-11-27：开放订单保留与恢复实现

- 用户目标：停止、替换或重启容器时不主动撤销开放订单，并在启动后重新加载。
- 实际改动：实现 RecoveryStore、Binance 订单快照、Executor 恢复、READY/BLOCKED 门控、保留订单停止和 Condor 接管引导。
- 新发现：默认停止流程会撤单；保留订单需要独立停止链路。对账失败时必须禁止新订单和亏损退出，不能根据本地 Created 状态猜测交易所状态。
- 验证：Paper 场景、恢复单元测试和 Binance 只读适配器检查。
- 提交与部署：`feat/keep-open-orders-recovery` 分支和恢复镜像。
- 遗留问题：早期恢复曾出现旧订单撤销，需要按订单 ID 和最终状态继续定位。

## 2026-11-28：预算不足时撤销最远 TP

- 用户目标：现金不足且亏损退出尚未触发时，优先撤销超过设定距离的最远 TP，让系统恢复其他做市订单。
- 实际改动：增加 `no_budget_tp_cancel_distance_pct`；实盘设置为 5%，撤后进入 POSITION_HOLD，不自动重挂该 TP。
- 新发现：每次预算暂停只选择一笔最远候选；亏损退出锁和其他保护条件仍需优先。
- 验证：预算撤销回归和实盘镜像检查。
- 提交与部署：恢复镜像包含该功能。
- 遗留问题：预算状态在内存中，重启后清除。

## 2026-11-28：修复历史接管订单标记并核对重启

- 用户目标：部署最新修复并强制重启，停止链路不撤销任何订单，启动后重新加载。
- 实际改动：`merge_adoption_records()` 为历史 `adopted-*` 记录补写 `recovery_adopted=True`；补齐一个恢复协调器测试的异步开放订单 mock；服务器只更新接管脚本，不整目录覆盖。
- 新发现：旧接管记录没有标记时会被 PMM 刷新撤单。修复后 165 条接管记录全部有标记。重启后 2 笔撤单属于上次恢复后新建的普通订单，不是接管订单；普通恢复订单仍会被正常刷新规则处理。
- 验证：新增测试先以 KeyError 失败，修复后通过；完整回归 71 项通过。139 笔重启前订单中 137 笔接管旧订单保留，2 笔普通订单撤销，9 笔新增；健康检查正常且无恢复阻断日志。
- 提交与部署：`9a33867 fix: mark previously adopted recovery orders`；容器 `bot_20261126161333-20261126-161343` 使用 `hummingbot/pmm-mister-loss-exit:v2.17.0-recovery`。
- 遗留问题：如果用户要求启动后普通策略订单也不允许首轮刷新撤单，需要单独确认并实现，不得声称当前已经满足。

## 2026-11-28：建立项目技能与持续记忆

- 用户目标：在远程仓库中建立并持续维护 Condor 运维技能，记录每次完成的工作和新发现。
- 实际改动：新增 `.agents/skills/condor-pmm-mister-ops/`，包含技能、当前状态和追加式操作日志；README 增加项目技能入口。
- 新发现：项目记忆需要区分带时间戳的快照和当前实测；每次任务完成后必须更新当前状态与操作日志，且不得记录秘密值。
- 验证：校验 YAML 元数据、目录命名、引用文件、日志字段和秘密值扫描，并生成可解包的 `.skill` 归档。
- 提交与部署：提交到 `feat/keep-open-orders-recovery`；不修改运行中的 Bot。
- 遗留问题：项目技能是否自动出现在客户端技能列表取决于客户端重新扫描；仓库记忆不能替代实时服务器验证。

## 2026-11-28：定位长时间未挂单的恢复阻断

- 用户目标：检查服务器 Bot 状态，确认为何很久没有下新订单。
- 实际改动：无 Bot、配置、订单或运行代码改动；只读取容器、日志、Binance 开放订单和恢复记录。
- 新发现：15:54:34 UTC 运行时恢复保存出现 `duplicate order id` 并将 Controller 置为 BLOCKED，此后没有新挂单；最后完整成交为 16:05:15 UTC。容器和健康脚本仍显示正常，说明健康脚本未覆盖运行中 Controller 的内存阻断状态。磁盘恢复文件没有重复且只读诊断返回 READY，与内存状态不同。
- 验证：17:11 UTC 容器 running、健康脚本 healthy；17:13 UTC 交易所快照为 143 笔开放订单（4 BUY、139 SELL），磁盘有 176 个 Executor、179 个唯一订单引用且无重复。
- 提交与部署：仅更新项目记忆；无部署、无重启。
- 遗留问题：需要复现运行时重复引用并修复；修复前可通过经授权的重启临时恢复，但这不会消除根因，且必须重新执行保留订单检查。

## 2026-11-28：修复 TP 完成后的重复恢复快照

- 用户目标：修复导致 Controller BLOCKED、长时间停止新挂单的重复订单引用。
- 实际改动：在 `ExecutorRuntimeRestorer.snapshot()` 中规范化 TP/close 别名；同一订单同时位于两个运行时字段时只序列化 `take_profit_order`，不再重复写入 `close_order`。新增 TP 完成事件回归，并显式重置预算保护以保证测试隔离。
- 新发现：`process_order_completed_event()` 将已完成 TP 同时赋给 close 而不清空 TP；错误不会立即出现，而是在后续保存恢复快照时触发。磁盘文件保持最后一次有效状态，因此磁盘 READY 与运行内存 BLOCKED 可以同时存在。
- 验证：新增测试在旧代码因 close_order 非空而失败，修复后通过；隔离容器中去重后的完整回归 68 项全部通过。
- 提交与部署：代码和记忆提交到功能分支；尚未部署或重启实盘 Bot。
- 遗留问题：需要在用户确认后构建/部署修复并执行保留订单重启；当前内存 BLOCKED 不会自行解除。其他不同字段的订单别名仍需保持 RecoveryStore 严格校验。

## 2026-11-28：部署 TP 快照修复并恢复实盘挂单

- 用户目标：将重复恢复快照修复部署到服务器，按保留订单方式重启并恢复交易。
- 实际改动：构建 `hummingbot/pmm-mister-loss-exit:v2.17.0-recovery-tp-dedup`，备份配置和 docker inspect，使用现有重建脚本保留挂载与配置；接管引导后以 SIGKILL 跳过停止撤单流程，再重建同名容器。
- 新发现：重建脚本启动后 5 秒的首次健康检查可能早于策略日志就绪，稍后实测为 healthy，不能把首次 `strategy did not start` 直接当作最终失败。普通策略订单仍可能在启动后刷新撤单。
- 验证：新镜像完整回归 68 项通过，恢复文件校验值与修复一致。重建前 167 条接管记录全部有标记；142 笔订单基线中 141 笔保留，1 笔普通 BUY 被正常刷新撤销，部署后快照有 4 笔新增。17:39–17:41 UTC 持续出现新 BUY 成交和新 SELL TP，无重复订单或恢复阻断日志；恢复文件检查为 179 个 Executor、184 个唯一订单引用、无重复。
- 提交与部署：代码提交 `8d73efb`；实盘容器切换到 `v2.17.0-recovery-tp-dedup`，健康检查 healthy。
- 遗留问题：观察期内尚未覆盖所有未来 TP 成交场景，仍需通过后续日志持续确认；健康脚本对内存 BLOCKED 的识别缺陷仍未单独修复。

## 2026-11-28：健康检查覆盖恢复阻断

- 用户目标：避免容器和健康脚本显示正常，但 Controller 实际已 BLOCKED 并停止新挂单。
- 实际改动：`health_check()` 同时检查当前容器标准输出和最新启动后的日志文件；发现 Order/Executor recovery blocked 时返回 `order recovery blocked`，旧启动周期的历史错误不参与判断。服务器开发目录只更新该检查脚本。
- 新发现：原健康检查只判断进程和策略启动日志，无法反映后续内存阻断；文件日志必须截取最近一次 startup 之后的内容，避免历史故障永久误报。
- 验证：两个新增测试在旧代码均返回 healthy 而失败，旧历史错误测试通过；修复后重建脚本 22 项测试通过，完整 pytest 回归 45 项通过（6 个上游 Pydantic 弃用警告）。服务器实盘只读检查为 healthy。
- 提交与部署：脚本和测试提交到功能分支；服务器检查脚本已更新，无镜像或 Bot 改动，无重启。
- 遗留问题：该检查依赖恢复错误日志；若要获得实时结构化状态，可另行增加显式 READY/BLOCKED 状态输出。

## 2026-11-28：Condor 页面接入恢复阻断并完成多锁修复

- 用户目标：让 Condor 页面显示 Controller 内存 BLOCKED，而不是仍显示 running。
- 实际改动：Bot 的 custom_info 新增 recovery_state / recovery_blocked；Condor API 在任一 Controller 阻断时将 Bot 总状态改为 error，并返回 recovery_blocked 与错误说明。更新服务器 API 文件并重启 API，Bot 使用新遥测镜像保留订单重建。
- 新发现：前端已对 error 显示红色，无需改前端。遥测部署后发现可稳定复现的 multiple loss exit locks：磁盘有 5 条 COMPLETED、0 条锁，但恢复后 COMPLETED 被重新视为持锁。重启只能临时清除内存状态，不能解决根因。
- 验证：Bot 状态发布和 API 映射测试均先失败后通过；Condor 相关回归在 asyncio auto 模式下 76 项通过。多锁修复回归先失败后通过，完整策略 pytest 45 项通过。实际 API 在阻断时显示 error / true，最终显示 running / false / READY；健康检查 healthy，新订单恢复。最终订单基线 152 笔，150 笔保留、2 笔普通订单刷新撤销、4 笔新增。
- 提交与部署：HummingBirds `12d05cd`（状态发布）和 `26d24da`（多锁修复）；Condor API 本地提交 `2ee1a45`。实盘镜像 `v2.17.0-recovery-telemetry-lock-fix`，API 已重启。
- 遗留问题：没有可控制的已打开浏览器标签，未做视觉截图验证；旧亏损退出文件仍会触发 Unfinished loss exit record 警告，需另行审查清理逻辑。Condor API 提交未宣称推送到其上游仓库。

## 2026-11-28：清理已完成的旧亏损退出记录

- 用户目标：修复旧亏损退出文件在每次重启后反复触发 Unfinished loss exit record 警告的问题。
- 实际改动：LossExitRecoveryStore 在主恢复记录加载后逐条核对旧文件；只删除 COMPLETED / TERMINATED、无锁、无活动退出单且无需对账的记录。ACTIVE、Executor 缺失、记录不可读或仍需对账的文件全部保留并继续告警。部署新镜像并保留订单重建。
- 新发现：旧文件采用随机 run_id，新进程只清理自己的新文件，导致历史文件永久存在。实盘旧记录对应 Executor 实际已 COMPLETED、无锁、active_order_id 为空且 reconciliation_required=false，可安全清理。
- 验证：已完成清理测试在旧代码失败，修复后通过；活跃记录和缺失 Executor 保留测试通过；完整策略 pytest 45 项通过。部署后旧 JSON 文件数从 1 降为 0，最新启动日志无 Unfinished loss exit record，健康检查 healthy，Condor 为 running / READY / false，并出现新订单和成交。153 笔部署前订单全部保留，新增 5 笔。
- 提交与部署：`784ef79 fix: clear resolved loss exit recovery records`；实盘镜像 `v2.17.0-recovery-legacy-cleanup`。
- 遗留问题：无；后续仍需保留主恢复记录作为清理旧退出文件的安全依据。

## 2026-11-28：确认最新版本并保留订单重启

- 用户目标：将服务器部署切换到最新版本并重启生效。
- 实际改动：核对镜像标签和关键文件校验值，确认当前镜像已对应最新策略提交 784ef79；未重新构建。备份配置和 docker inspect，接管当前开放订单后以 SIGKILL + docker start 重启原容器。
- 新发现：远程分支之后的提交仅为文档记忆，不需要新的策略镜像。重启前出现两次 SSH 握手重置，均未执行远端操作；60 秒退避后连接恢复。
- 验证：176 条接管记录全部有标记，无退出锁；重启后 healthy、running、READY、recovery_blocked=false，出现新挂单；旧 JSON 文件数为 0，无恢复阻断或 Unfinished loss exit record。158 笔重启前订单全部保留，新增 2 笔。
- 提交与部署：运行镜像 `v2.17.0-recovery-legacy-cleanup`；本次仅更新项目记忆。
- 遗留问题：无。

## 2026-11-29：确认 PMM 多档位扩展方式

- 用户目标：确认当前 BUY/SELL 各两个 spread 是否可以增加更多档位。
- 实际改动：无配置、代码、订单或容器改动；只读当前实盘配置和 PMM 代码。
- 新发现：spreads 列表可以直接扩展，对应 amounts_pct 必须同步配置；所有 BUY/SELL 权重统一归一化，增加档位不会自动增加预算。当前 max_active_executors_by_level 是每档限制而非全 Bot 总限制，TP 距离过滤仍逐档生效。
- 验证：当前两档 spreads 均为 [0.0028, 0.0086]、权重均为 [2, 1]；给出了四档配置和资金分配示例，未执行实盘变更。
- 提交与部署：仅更新项目记忆；无部署、无重启。
- 遗留问题：用户尚未指定目标档位数、spreads 和每档权重，不能直接修改实盘。

## 2026-11-29：实盘 Bot 例行只读状态检查

- 用户目标：检查服务器 Bot 当前是否正常运行。
- 实际改动：无配置、代码、订单或容器改动；读取健康状态、Condor API、最近两小时日志和 Binance 开放订单。
- 新发现：Bot 持续有新挂单和成交，最近两小时没有恢复阻断、预算不足或旧退出记录警告；旧 JSON 文件数保持 0。
- 验证：11:16 UTC 容器 running、healthy，Condor 为 running / READY / recovery_blocked=false；155 笔开放订单（8 BUY、147 SELL），154 OPEN、1 PARTIALLY_FILLED，最近一笔新 BUY 为 11:16:18 UTC。
- 提交与部署：仅更新项目记忆；无部署、无重启。
- 遗留问题：无。

## 2026-11-29：完成 L1 Tiny 子做市设计

- 用户目标：在 L1 内部创建独立 Tiny BUY/SELL、金额、TP 和冷却，跟随 L1 生命周期，并在特定条件下把 Tiny TP 剩余数量并入 L1 TP。
- 实际改动：仅编写设计规格和项目记忆，无策略代码、配置、订单或容器改动。
- 新发现：确认采用 Controller TinyCoordinator 复用 PositionExecutor；合并使用方案 A，L1 TP 价格不变，只合并当前剩余数量。合并需同时满足父 L1 已成交和 Tiny TP 超出新 L1 范围；合并后完全继承 L1 生命周期。普通 L1 刷新不启动 Tiny 冷却，实际成交周期结束后需同时等待新 L1 和冷却。
- 验证：分段确认组件隔离、事件与合并动作链、恢复测试和上线边界；书面自审补充单侧 L1 刷新、父 L1 方向对应、DUAL_EXIT 和多虚拟仓位按比例分摊规则。无占位符或未决语义。
- 提交与部署：设计文档提交到功能分支；未实现、未部署、未重启。
- 遗留问题：等待用户审核书面规格，批准后才能制定实施计划。

## 2026-11-29：完成 Tiny 分阶段实施计划

- 用户目标：在书面 Tiny 设计确认后制定可执行实施计划。
- 实际改动：新增八任务实施计划，覆盖配置、纯状态机、入场动作、Controller 集成、虚拟仓位合并、恢复遥测和 Paper 验收；无策略代码或实盘改动。
- 新发现：计划自审修正了跨代次保留后冷却的 not_before_generation、merge_id 初始化与恢复、虚拟仓位分配函数和合并测试夹具，保证接口前后一致。
- 验证：按规格逐节核对任务覆盖，完成占位符、类型和格式检查；每个任务均包含失败测试、实现、回归和提交边界。
- 提交与部署：计划与记忆提交到功能分支；未实现、未部署、未重启。
- 遗留问题：等待用户选择子代理分任务执行或当前会话内联执行；实盘 Tiny 启用仍需单独参数确认和授权。

## 2026-11-29：完成 L1 Tiny 实现与全分支审查

- 用户目标：按已批准的设计和计划，以子代理驱动方式实现 L1 Tiny 子做市功能。
- 实际改动：完成配置、TinyCoordinator、成对入场收尾、L1 集成、价格不变合并、虚拟盈亏、统一风控、两阶段恢复、Condor 遥测、示例和文档；Tiny 默认关闭。
- 新发现：审查推动了取消终态后才更新 TP、迟到成交去重、DUAL_EXIT 独立选边、实际 TP 剩余数量、风险敞口、预算隔离、合并拒绝/回退、历史成交与聚合基线等安全修复。无完整历史标记的旧 Tiny 快照一律 BLOCK，不猜测成交。
- 验证：八项任务均通过独立审查；最终全分支审查 Ready to merge: Yes，无剩余代码发现。最终从当前提交 8cf3b4c 归档构建 `v2.17.0-tiny-dev-8cf3b4c`，显式全文件 pytest 312 passed；默认发现和 unittest 也通过。旧 tiny-dev 标签曾停留在 73a2280，已明确排除。
- 提交与部署：最终代码提交 `8cf3b4c fix: enforce Tiny history markers and aggregate deltas`；无实盘启用、配置修改或 Bot 重启。
- 遗留问题：确定性事件与镜像测试不等于真实 binance_paper_trade 市场验证；启用前需完成真实 Paper 验证、参数确认和单独实盘授权。

## 2026-11-29：本地合并 main 并更新 Tiny PR

- 用户目标：选择本地合并 main，同时推送并创建/更新 Pull Request。
- 实际改动：确认 main 工作区干净并同步远程引用，将功能分支快进合并到本地 main；更新现有 PR #1 的标题、恢复与 Tiny 功能说明、验证证据和启用边界。保留工作区和功能分支。
- 新发现：PR #1 原内容仅描述早期恢复功能，现已补充 Tiny、全部安全修复和默认关闭边界；无需要新建第二个 PR。
- 验证：从本地 main 合并结果归档源码并构建 `v2.17.0-tiny-main-5be7a66`，显式全文件测试 312 passed；随后仅更新文档记忆。
- 提交与部署：本地 main 已合并，远程功能分支和 PR 已更新；未推送 main，未启用实盘或重启 Bot。
- 遗留问题：PR 保持 Draft，等待真实 binance_paper_trade 验证和后续启用决策。


## 2026-11-30：真实 Paper 验证与 LIMIT_MAKER 根因修复

- 用户目标：在独立 `binance_paper_trade` 实例中使用真实公共行情验证 Tiny 与 L1 的下单、成交、TP、冷却和恢复，不启用实盘 Tiny。
- 实际改动：提交 `4a9a6c3` 为 Paper 配置增加订单类型防护，实际使用的 `LIMIT_MAKER` 会明确报错并要求改用 `LIMIT`；无 TP、Tiny 关闭和非 Paper 场景保持兼容。同步修正示例和测试夹具。新 Paper 实例使用 LIMIT、独立余额和禁用 MQTT 的配置，不带临时诊断挂载。
- 新发现：Hummingbot 2.17.0 的 PaperTradeExchange 只把 MARKET/LIMIT 放入模拟订单簿；LIMIT_MAKER 虽发 Created，但价格为 0、撤单无终态，导致 L1 和 Tiny 都卡住。Paper 恢复开关未设置时状态为 DISABLED；打开后当前适配器会明确 BLOCK，因为仅支持真实 Binance。
- 验证：新防护严格先 RED 后 GREEN，独立复审最终 Ready to merge: Yes；从 `4a9a6c3` 归档构建镜像并显式运行全部测试文件，326 passed、6 条既有弃用警告。真实 Paper 在 03:04:10 UTC 出现 Tiny SELL 成交并创建 BUY TP，03:06:00 TP 成交，03:07:01 冷却结束且新 L1 代次到来后重建 Tiny 对，03:07:06 再次成交；开放 TP 期间不重建 Tiny。03:08:06 也观察到普通 L1 SELL 成交和 TP。优雅停止的市价收尾发生在旧进程 shutdown，不是恢复过程。打开恢复开关后模拟崩溃重启，日志明确 BLOCK 且新增订单为 0。
- 提交与部署：镜像 `hummingbot/pmm-mister-loss-exit:v2.17.0-tiny-paper-4a9a6c3` 仅用于隔离 Paper；`pmm-tiny-paper-v1` 和 `pmm-tiny-paper-v2` 最终均停止，日志和六个配置/数据/日志卷保留。实盘容器和配置未改。
- 遗留问题：真实 Paper 尚未自然触发 Tiny→L1 合并；Paper 没有完整恢复适配器，只能验证安全 BLOCK，不能宣称恢复验收通过。PR 继续保持 Draft，不启用实盘 Tiny。


## 2026-11-30：实现并验证 Paper 崩溃恢复适配器

- 用户目标：补充 Paper 专用恢复适配器，重新执行崩溃恢复，并继续观察真实 Tiny→L1 合并；不启用实盘。
- 实际改动：新增 PaperOrderRecoveryAdapter、当前 Bot SQLite/JSON 交叉核对、Paper 未成交入场重建、Tiny TP 剩余量续挂、READY 硬门控和幂等控制循环启动；补充设计、计划、README 和组合回归。
- 新发现：Paper 恢复不仅需要适配器，还必须处理多 Executor 部分失败、aggregate/详细成交晚到、canonical 状态和 RunnableBase 只有 NOT_STARTED 才启动控制循环等边界。所有审查发现均已修复，当前/历史 TP 共用同一规范化逻辑。
- 验证：任务级与整体审查最终 Ready to merge: Yes；最终代码镜像 `v2.17.0-tiny-paper-recovery-7ee07da` 显式全文件 364 passed。真实 Paper v4 连续两次 SIGKILL 均保持原 cycle/Executor，并分别续挂一个价格 761.7802、剩余数量 0.0131402 的 LIMIT SELL TP；无 MARKET、无 BLOCK、无额外 Tiny 入场对。
- 提交与部署：代码提交至 `7ee07da`，说明文档至 `c4071d9`；功能分支已推送。仅运行隔离 Paper，实盘未改。
- 遗留问题：真实自然 Tiny→L1 合并仍在独立观察中；合并结果另记，不以单元测试替代真实事件。


## 2026-11-30：自然 Tiny 合并观察未触发并停止 Paper

- 用户目标：完成真实公共行情下的自然 Tiny→L1 合并观察，并安全收尾隔离实例。
- 实际改动：无策略代码或实盘改动；对 v4 的恢复后 Tiny 周期持续观察 10 分钟，随后停止 v4。
- 新发现：观察期间 Tiny 状态保持 TP_ACTIVE，cycle 未变化，applied_merge_ids 始终为空；没有自然合并事件。不能将确定性合并测试描述为真实合并验收。
- 验证：后台观察正常结束并保存 merge-observation.json；v1-v4 最终均为 Exited(0)，日志与数据卷全部保留；实盘容器仍运行且未被本次操作修改。
- 提交与部署：仅更新项目记忆和 Draft PR；无镜像或 Bot 部署。
- 遗留问题：真实 Tiny→L1 合并未观察；如后续需要该项验收，应另开隔离实例并设计更容易合法出现父 L1 成交与 Tiny TP 越界的参数，不篡改数据库或订单状态。


## 2026-11-30：更正合并观察并修复 Prepare 前快照阻断

- 用户目标：以最终修复版本重新验证真实 Tiny→L1 合并，不修改实盘。
- 实际改动：修复 Prepare 前持久化误阻断；新增共享 `is_unstarted_merge_checkpoint()`；真正 pre-dispatch 可安全回滚续挂后重试，Prepare 后未 dispatch 窗口保留原 merge ID 继续。更新设计验证记录和 PR。
- 新发现：此前“v5 未触发”结论不准确。v5 日志在 06:21:59 UTC 明确出现 `Tiny coordinator and source merge checkpoints conflict`，证明合并已触发但被前置快照校验阻断。MARKET 前置实验另因 Paper 多段成交数量精度不一致安全 BLOCK，不适用于该验收。
- 验证：真正 pre-dispatch 与 Prepare 后双窗口均完成真实 Orchestrator/恢复组合测试；父数量保持 0.84，无额外 Tiny 入场，旧 merge ID 不误标应用。整体复审 Ready to merge: Yes；最终镜像 `v2.17.0-tiny-paper-merge-251052d` 全文件 371 passed。
- 提交与部署：代码提交至 `251052d` 并推送，本地 main 同步；仅隔离 Paper 使用新镜像，实盘未改。
- 遗留问题：最终 LIMIT 自然合并正在 v8 复验，结果另记；观察未完成前保持 Draft。


## 2026-11-30：完成最终 LIMIT 合并观察并停止全部 Paper

- 用户目标：完成修复后自然合并复验并安全结束隔离测试。
- 实际改动：v8 使用最终 `251052d` 镜像和 LIMIT 参数观察 10 分钟，随后停止；无策略或实盘改动。
- 新发现：本轮未出现 applied merge，真实合并仍未完成验收；与旧 v5 的前置校验阻断不同，v8 日志没有 ERROR 或 recovery blocked。
- 验证：观察文件保存于服务器 v8 目录；v1-v8 最终均为 Exited(0)，日志和数据卷保留，实盘容器未改且仍运行。
- 提交与部署：仅更新项目记忆与 Draft PR；无部署。
- 遗留问题：真实自然 Tiny→L1 合并未通过；后续如需继续，应制定新的针对性合法行情测试方案，而不是无限重复相同观察。


## 2026-11-30：可控真实连接器完成 Tiny 合并集成验收

- 用户目标：用可控行情驱动的连接器集成测试主动覆盖合并条件，不再依赖随机公共行情等待。
- 实际改动：新增 `tests/paper_controlled_merge_regression.py`；真实 PaperTradeExchange、CompositeOrderBook、Controller、Orchestrator 和 PositionExecutor 完成 BUY 侧合并。修复 Merge 动作前 READY 持久化误报父收据缺失的问题。
- 新发现：Merge 返回前写入运行 dispatch latch，而动作前 persist 时父 TP 尚未撤销，旧校验误报 `Tiny parent merge receipt is missing`。新增严格谓词仅在无副作用窗口规范化磁盘 action 副本；父 pending/applied 或任何冲突均不命中，运行 latch 不变。
- 验证：真实 Connector 原生 Created/Filled/Completed/Cancelled，无手工 Executor 事件调用；父 L1 与 Tiny 实际成交、另一侧撤单、TP、Prepare/Merge/Finalize 全部通过。父 TP 价格不变，父+Tiny 剩余数量、虚拟 lot、entry quote 和非零费用守恒，源 Tiny COMPLETED，无额外 Tiny 入场。独立审查 Ready to merge: Yes；主会话从 d691344 归档构建镜像并全文件复验 373 passed。
- 提交与部署：最终代码/测试提交 `d691344`；验证镜像 `v2.17.0-tiny-paper-controlled-merge-d691344`。未联网测试公共行情，未修改服务器 Bot 或实盘。
- 遗留问题：新场景是确定性 BUY 侧整单 Paper 撮合，不覆盖 SELL 真实连接器镜像、部分成交、网络排队或本次新增 SIGKILL；自然公共行情合并仍未发生。PR 保持 Draft，不启用实盘。


## 2026-11-30：双向真实连接器合并覆盖并保留订单部署

- 用户目标：补 SELL 侧真实连接器合并测试，若没问题则直接部署服务器。
- 实际改动：新增 SELL 侧真实 PaperTradeExchange 合并场景；修复旧 quickstart 容器保留订单停止回退。部署实盘镜像 `v2.17.0-tiny-paper-controlled-merge-0755aac`，保持 Tiny 关闭。
- 新发现：旧 quickstart 没有新 CLI bot 元数据，首次 `hbot stop --keep-open-orders` 返回 code 2，原脚本 SIGUSR2 回退无效且未删除容器。`0755aac` 仅在接管完成后的 code2 分支使用 SIGKILL，持续 Running 会报错且不会继续 rm/run。
- 验证：SELL 独立成交、另一侧撤单、BUY TP、越界 Prepare/Merge/Finalize、价格/数量/lot/费用守恒均通过；独立审查无剩余问题。主会话最终全文件 375 passed。实盘恢复 READY、0 差异、0 锁，170 笔基线中 169 笔保留，1 笔按既有预算远 TP 规则撤销，1 笔新增；当前 170 笔开放订单，Tiny=false。
- 提交与部署：SELL 测试 `41bf2da`，旧容器停止修复 `0755aac`；实盘容器已切换到该镜像并正常运行，配置未改。
- 遗留问题：可控双向 Paper 合并不覆盖真实部分成交、网络排队或本次新增 SIGKILL 对账；自然公共行情合并仍未发生。首次 5 秒健康检查可能早于日志就绪，需要看后续实际启动证据。


## 2026-11-30：修复旧 Controller 挂载覆盖并显式关闭 Tiny

- 用户目标：确认实盘配置中看不到 `tiny_enabled` 的原因，并确保新版本真正部署。
- 实际改动：`condor_recreate.py` 新增 `--use-image-controllers`；只移除 `/home/hummingbot/controllers` 旧代码挂载，其他实例挂载保留。实盘配置备份后显式追加 `tiny_enabled: false`，并使用 `eb3bf24` 镜像保留订单重建。
- 新发现：镜像本身包含新 Controller，但原容器整个 controllers bind mount 覆盖了它，导致运行类没有 tiny_enabled。不能只看镜像标签判断运行代码版本。旧 quickstart 停止回退已由 `0755aac` 修复并用于本次重建。
- 验证：新选项独立审查通过，主会话全文件 380 passed。部署后运行类包含 tiny_enabled 且默认 False，Condor Config 页面实际显示 `tiny_enabled: false`。170 笔基线中 167 笔保留，2 笔预算远 TP 撤销、1 笔普通刷新，8 笔新增，对照时 175 笔开放订单；无停止链路撤单。
- 提交与部署：代码提交 `eb3bf24`；实盘镜像 `v2.17.0-tiny-paper-controlled-merge-eb3bf24`，配置和代码挂载已修正，Bot running。
- 遗留问题：预算拒绝订单的只读恢复诊断存在一条本地 OPEN / 交易所 UNKNOWN 的落账时序差异；当前启动日志无恢复 BLOCK，但需继续观察，不宣称全部诊断 READY。自然公共行情合并未发生，实盘 Tiny 未启用。


## 2026-11-30：用户启用 Tiny 后确认尚未经重启生效

- 用户目标：自行添加完整 Tiny 参数并在实盘配置中启用。
- 实际改动：无代码、订单或容器改动；只读检查配置、容器启动时间、恢复记录和订单日志。
- 新发现：配置在 10:25 UTC 保存为 true，每侧 20 USDT、spread 0.0012、TP 0.0028、冷却 60 秒、LIMIT；容器启动于 10:01 UTC，早于配置修改。当前仍为 WAIT_L1/generation 0，Tiny Executor 和订单均为 0，不能将配置 true 当作运行已启用。
- 验证：参数满足当前 L1 最小 spread 0.0028 和最低 5 USDT 约束；当前无恢复 BLOCK。配置与运行状态的时间差是未生效的直接证据。
- 提交与部署：仅更新项目记忆；未重启或部署。
- 遗留问题：需要用户明确选择后，按保留订单流程重启并检查实际 Tiny 订单、预算和恢复状态。


## 2026-11-30：按确认保留订单重启以启用 Tiny

- 用户目标：确认重启，使已添加并启用的实盘 Tiny 配置生效。
- 实际改动：部署前验证用户授权的 Tiny 参数，使用 eb3bf24、`--keep-open-orders --use-image-controllers --yes --live` 重建原 Bot；配置和镜像不变。
- 新发现：重启前 170 笔开放订单，恢复 READY、0 差异、0 锁，之前失败订单的时序差异已消失。重建后首次 5 秒健康检查仍早于日志就绪；当前 Tiny 为 WAIT_L1，需要等待新的 L1 报价代次，不能立即判定失败。
- 验证：容器 running，使用 eb3bf24 和镜像内 Controller；正在后台覆盖 900 秒刷新周期监控首批 Tiny Executor 和订单。
- 提交与部署：实盘容器已重启；仅更新项目记忆，无代码修改。
- 遗留问题：首批 Tiny 订单尚未出现；监控完成前不得宣称实盘启用或成交已经验证。


## 2026-11-30：Tiny 监控确认等待新 L1 入场报价

- 用户目标：确认重启后实盘 Tiny 是否已产生首批订单。
- 实际改动：无代码、配置、订单或容器改动；完成覆盖 900 秒刷新周期的只读监控，并检查当前 L1 Executor 状态。
- 新发现：20 分钟后仍为 WAIT_L1、0 Tiny Executor/订单。当前 buy_0/sell_0 没有 OPEN 或 PARTIALLY_FILLED 的入场报价，现有 L1 均已 FILLED 并在管理 TP/持仓。配置独立校验为 true；等待新的有效 L1 入场对是当前状态下的预期行为，不应使用旧成交价强行创建 Tiny。
- 验证：容器运行正常，无恢复 BLOCK；监控正常结束，未发现 Tiny 创建事件。首批 Tiny 订单仍未出现。
- 提交与部署：仅更新项目记忆和 PR 状态；无重启或部署。
- 遗留问题：需要等待市场与资金条件产生新的 L1 入场报价，再验证首批 Tiny 订单；不通过修改策略边界或继续重复重启来绕过等待。


## 2026-11-30：实盘首批 Tiny 部分成交与 TP 已完成

- 用户目标：在启用并重启后重新检查当前实盘 Tiny 状态。
- 实际改动：无代码、配置、订单或容器改动；读取运行记录，并用 Binance 只读适配器直接核对三笔订单。
- 新发现：Tiny BUY 原数量 0.025 ZEC，实际部分成交 0.008 后 CANCELED；实际 SELL TP 为 0.007 ZEC、价格 775.68，交易所直查 FILLED。Tiny SELL 入场未成交并结束，其过早取消订单的交易所直查返回 UNKNOWN，本地已有终态且零成交。
- 验证：当前周期 c51cf8d5… 为 TP_WAIT_REFRESH，generation 3；冷却已结束，但只有 1 个开放 BUY L1 报价，尚未满足完整重建条件。当前启动周期无 ERROR、无恢复 BLOCK。首批真实成交和 TP 已有直接交易所证据。
- 提交与部署：仅更新项目记忆和 PR 验证记录；无部署或重启。
- 遗留问题：这是部分入场后按可下单数量完成 TP，不能宣称 20 USDT 全部成交或完整周期净利润。下一轮仍需等待完整 L1 条件；实盘合并和更多市场情形继续观察。


## 2026-11-30：修复实盘 Tiny 新周期交接阻断

- 用户目标：继续检查实盘 Tiny 运行，确认下一轮是否正常。
- 实际改动：修复 ENTRY_ACTIVE 新周期与已退休旧 Tiny 记录的校验、pre-Create 崩溃重试，以及 merge_finalized 但仍有活跃 entry 的误判；使用 `ddc73db` 镜像保留订单重建实盘 Bot。
- 新发现：11:41 UTC 出现 `Tiny runtime cycle and config/coordinator cycle differ`。原因是新 cycle 在 Create 前写入 Coordinator，而动作前快照仍是已退休旧周期记录。退休判定现在还强制 open entry 已终态，避免 finalized 掩盖活跃入场。
- 验证：真实 READY 新周期 persist、pre-Create 重启重试、活跃旧 TP/entry 阻断和混合退休记录均通过；独立复审无剩余问题。主会话全文件 391 passed。部署前恢复 READY、0 差异、0 锁，当前新启动周期无恢复错误。
- 提交与部署：核心修复 `9034ea0`，入场终态补强 `ddc73db`；实盘已切换至 `v2.17.0-tiny-cycle-handoff-ddc73db`，配置 Tiny=true 不变。160 笔基线中 157 笔保留，2 笔预算远 TP 撤销、1 笔普通刷新、8 笔新增，无停止链路撤单。
- 遗留问题：下一轮 Tiny 正在监控，部署完成不等于新周期已验证；实盘自然合并仍未发生。


## 2026-11-30：周期修复后无新阻断，等待完整 L1 条件

- 用户目标：完成修复后下一轮 Tiny 周期监控。
- 实际改动：无代码、配置、订单或容器改动；后台监控新周期和新恢复错误，结束后再次只读检查。
- 新发现：监控期间未出现新的恢复 BLOCK，但也未形成新 Tiny 周期。12:48 UTC 当前只有 1 个开放 BUY L1 报价，缺少完整条件；上一周期 c51cf8d5… 保持 TP_WAIT_REFRESH。
- 验证：容器 running，使用 ddc73db 镜像；当前启动周期 ERROR=0、recovery BLOCK=0。没有再次出现旧周期/新 cycle 校验错误。
- 提交与部署：仅更新项目记忆和 PR 监控结果；无部署或重启。
- 遗留问题：下一轮 Tiny 仍待新的完整 L1 入场条件；不能因长时间等待而强制使用旧成交价，也不宣称实盘新周期已成交。


## 2026-11-30：修复 close-only 已完成 Tiny 的退休判定

- 用户目标：继续处理周期修复后再次出现的相同 BLOCK，并完成部署验证。
- 实际改动：退休判定允许 TP/close 中恰好一个非空且 FILLED；两个都有、都空或非 FILLED 均拒绝。使用 `fd36d94` 镜像保留订单重建实盘 Bot。
- 新发现：12:50 UTC 同一错误复发，真实现场记录是 entry_finished/terminal、有实际成交、open/TP 为空、close_order FILLED。TP 已规范化到 close，而旧判定只接受 TP 字段。不能将这种完成记录误判为活跃。
- 验证：真实现场结构通过完整 READY persist、Create、pre-Create 恢复及同 band 重试；独立审查无剩余问题，主会话全文件 398 passed。13:18 UTC 新实例启动，当前 ERROR=0、recovery BLOCK=0。
- 提交与部署：代码提交 `fd36d94`；实盘镜像 `v2.17.0-tiny-cycle-handoff-fd36d94`。141 笔基线中 138 笔保留，1 笔预算远 TP 撤销、2 笔普通刷新、9 笔新增，无停止链路撤单。
- 遗留问题：下一轮 Tiny 正在监控；只有实际新周期和后续成交出现后，才能确认现场修复生效。实盘自然合并未发生。


## 2026-11-30：实盘 Tiny→L1 合并已实际执行

- 用户目标：确认 close-only 周期修复后的下一轮运行和是否出现真实合并。
- 实际改动：无代码、配置或容器改动；只读监控、运行时记录核对，并直接查询 Binance 原父 TP、Tiny TP 和合并 TP。
- 新发现：13:36 UTC 出现 merge ID 4bc499f0…，原父 TP 0.132 ZEC、774.05 撤销，Tiny TP 0.007 ZEC、775.68 撤销，新合并 TP 0.139 ZEC、价格保持 774.05 且 OPEN。父 Executor 已应用 merge，源 Tiny merge_finalized=true；当前无 ERROR/恢复 BLOCK。
- 验证：价格与数量由交易所直接确认，0.132+0.007=0.139；父虚拟 lot 剩余 0.132、Tiny lot 剩余 0.007，合计 0.139。协调器磁盘仍显示 MERGE_CANCELLING，尚未刷新 MERGED，不能与实际订单完成混为一谈。
- 提交与部署：无新部署；更新项目记忆和 PR 实盘合并证据。
- 遗留问题：继续观察协调器最终落盘、新周期冷却和下一轮 Tiny；本次证据不承诺盈利，也不覆盖未来所有部分成交/网络竞态。


## 2026-11-30：合并后下一轮测试与实盘当前周期核对

- 用户目标：检查合并后协调器状态、下一轮 Tiny 和当前实盘是否正常。
- 实际改动：扩展真实连接器 BUY/SELL 用例到 Finalize 后的冷却、新 cycle 和两笔真实 LIMIT 入场；仅增强 cycle mismatch 诊断字段。使用 `3eabe6b` 镜像保留订单重启当前实例。
- 新发现：可控合并后下一轮未复现 BLOCK，两个方向均能正常创建下一对 Tiny。实盘 14:15 的一次过渡错误未在当前快照中形成永久不一致；当前快照直接校验为 VALID。一次监控筛选曾把历史 Tiny 误当新周期，已通过当前 cycle 和 Binance 订单 ID 排除假阳性。
- 验证：最终全文件 399 passed，独立审查无剩余问题。14:35 UTC 重启后当前 ERROR=0、恢复 BLOCK=0；128 笔基线全部保留，另有 7 笔新增。当前 cycle 9b32d376… 为 ENTRY_ACTIVE，Tiny BUY 0.026 ZEC @747.47 经 Binance 直查 OPEN、尚未成交。上一轮合并 applied/finalized 和状态落盘均已观察。
- 提交与部署：下一周期测试 `2698271`，诊断增强 `3eabe6b`；实盘已使用该镜像，配置 Tiny=true 不变。
- 遗留问题：当前周期 Tiny 尚未成交；继续观察实际成交、TP 和未来异常，不把 OPEN 订单称为成交。


## 2026-11-30：手动停止后恢复原 Bot，并保持 Tiny 关闭

- 用户目标：直接停止两个重复 Bot，恢复原 Tiny 配置实例；随后明确手动关闭 Tiny，要求不要再次开启。
- 实际改动：正常停止 `bot_20261130160116-20261130-160126` 和 `bot_20261130160658-20261130-160730`（两者停止窗口结束后均为 exit 137）；从归档恢复原 `bot_20261126161333-20261126-161343`，使用 `3eabe6b` 镜像和保留订单环境。首次启动因历史 BUY `x-MG43PCSNBZCUT6617fd6ad47e409ca` 未登记而 BLOCK；运行既有恢复引导，在 125 笔开放订单中登记 1 笔，Executor 总数由 246 增至 247，再执行保留订单重建。用户随后手动将配置改为 `tiny_enabled: false`，未再改动该开关。
- 新发现：归档配置为 false，与用户此前启用状态不一致；本次曾按此前意图恢复 true，但用户最新指令明确覆盖为 false。运行进程是否热加载手动配置未验证，不能仅凭 YAML 宣称运行时 Tiny 已停用。恢复后出现大量历史/恢复订单成交回报及 Binance `-2010` 余额不足错误，不能把这些全部归为本次新交易盈利。
- 验证：原容器 running，镜像为 `v2.17.0-tiny-cycle-handoff-3eabe6b`，保留停止撤单跳过环境。16:35 UTC 交易所快照共 135 笔非终态订单：120 SELL OPEN、1 SELL PARTIALLY_FILLED、14 BUY OPEN；原缺失 BUY 仍 OPEN。当前启动周期文件日志 422 行、恢复 BLOCK=0。配置只读复核为 false，两个重复实例均 exited。订单快照保存在 `/root/condor-backups/recreated-bots/bot_20261126161333-20261126-161343-open-orders-20261130T163557Z.json`。
- 提交与部署：原 Bot 已恢复运行；只更新项目记忆，无策略代码修改。后续不得自动开启 Tiny，也不得为启用 Tiny 重启。
- 遗留问题：运行中余额不足与订单恢复后的刷新仍需观察；本次不宣称所有 Tiny 生命周期或所有历史订单归属均已验证。


## 2026-11-30：回退实盘到 Tiny 功能之前的稳定版本

- 用户目标：说明 SSH 部署方式，并因 Web 操作和 Tiny 2.0 持续异常，将实盘回退到 Tiny feature 之前的版本。
- 实际改动：定位 Tiny 设计前的最后稳定代码 `784ef79` 和已验证镜像 `v2.17.0-recovery-legacy-cleanup`。隔离无网络测试发现旧版配置模型拒绝 8 个 `tiny_*` 额外字段；从内存移除后配置解析成功，现有恢复记录可加载，245 个 Executor 配置均可由旧版 `PositionExecutorConfig` 解析。备份配置、恢复记录和订单基线后，从实际 YAML 仅删除 8 个顶层 `tiny_*` 字段，使用保留订单重建流程切换到旧镜像；未使用 `--use-image-controllers`，因为该选项的当前探针专门要求 Tiny 字段，而原容器本就没有 controllers 源码挂载。
- 新发现：订单基线工具输出带 `ORDER_BASELINE_JSON=` 前缀，首次解析因直接 `json.loads` 失败而在任何配置/容器改动前中止；诊断后按前缀解析取得成功，不将此次失败描述为交易所空订单。旧版保留亏损退出、预算保护、TP 同向距离过滤、恢复遥测和旧记录清理，不包含 Tiny。
- 验证：容器 16:49 UTC 启动并 running，实际运行类 `PMMisterLossExitConfig.model_fields` 不含 `tiny_enabled`，配置无任何 `tiny_*` 键。回退前 98 笔非终态订单在回退后按客户端订单 ID 全部仍存在，缺失 0；对照时共 114 笔（89 SELL OPEN、1 SELL PARTIALLY_FILLED、24 BUY OPEN），新增 16。当前启动文件日志 351 行、恢复 BLOCK=0。备份与前后订单快照位于 `/root/condor-backups/pre-tiny-rollback/20261130T164846Z/`。
- 提交与部署：实盘已切换到 `hummingbot/pmm-mister-loss-exit:v2.17.0-recovery-legacy-cleanup`；只更新项目记忆，不回删仓库中的 Tiny 历史提交。
- 遗留问题：当前启动日志仍出现 Binance `-2010` 余额不足，回退不解决资金占用问题；恢复后策略仍会按既有规则刷新和成交，不能把全部新增订单或成交归为盈利。


## 2026-12-01：定位 BUY 有预算时远 TP 仍被撤销

- 用户目标：检查实盘 `no_budget_retry_seconds=60`、`no_budget_tp_cancel_distance_pct=0.1` 下，为什么 BUY 有预算仍会有超过 10% 的订单消失。
- 实际改动：只读核对运行配置、旧版预算代码和近期日志；未修改参数、代码、订单或容器。
- 新发现：`OrderBudgetGuard` 的状态只按 Controller ID 隔离，预算错误没有记录方向；`get_no_budget_tp_cancel_action()` 只检查全局 `no_budget_paused` 和距离，不要求预算失败方向与 TP 释放的资产方向一致。任意方向成交还会调用 `note_fill()` 清除同一个全局暂停。因此 BUY 有预算、BUY 新单成功与 BUY TP 被撤销可以同时发生。每次新的预算错误更新 `paused_at` 后，还允许继续选择下一笔最远候选。
- 验证：02:50:17 UTC 有 BUY `x-MG43PCSNBZCUT6618996221c7a9404` 创建成功，02:50:18 随即出现 `Cancel distant TP for no budget`，撤销 BUY TP `x-MG43PCSNBZCUT6618474b567629404`，距离 0.1094938726；02:52:09 也有同类 BUY 创建后远 TP 撤销。最近一笔明确的预算远 TP 撤销为 03:06:38，距离 0.1001908287，日志同时说明 `no replacement order was placed`。09:17 附近看到的普通撤单没有对应 `Cancel distant TP` 记录，应归类为策略刷新而非该预算功能。
- 提交与部署：仅更新项目记忆，无部署或重启。
- 遗留问题：需要方向化预算状态和候选过滤：BUY/USDT 不足只考虑撤销 BUY TP 释放 USDT，SELL/ZEC 不足只考虑撤销 SELL TP 释放 ZEC；`note_fill` 也应只解除对应方向暂停。若只需临时禁用该功能，可将距离参数设为 0，但这会关闭所有预算远 TP 撤销，本次未执行。


## 2026-12-01：方向化预算保护并部署 Tiny 前 hotfix

- 用户目标：立即修复 BUY 有预算时仍撤销另一侧远 TP 的问题，不带回 Tiny。
- 实际改动：从 `784ef79` 建立独立 `fix/no-budget-direction-pre-tiny` 工作区。`OrderBudgetGuard` 增加按方向保存的暂停、恢复和快照，同时保留无方向旧调用的兼容；普通 Executor 入场/TP 下单、预算错误和成交恢复传入对应方向；Controller 新入场只检查同方向暂停，远 TP 候选只接受 TP 方向与预算暂停方向匹配的订单，并按方向记录每次暂停已处理的撤销。遥测 `no_budget_side` 输出字符串，避免 Condor JSON 序列化问题。
- 新发现：默认 `pytest tests` 只收集 `test_*.py`，不会收集 `*_regression.py`，因此不能把默认 45 项称为全部文件。完整验证必须显式包含 `tests/*_regression.py tests/test_*.py`；含异步用例的主开发分支还需要 `--asyncio-mode=auto`。
- 验证：旧版基线 45 项通过。新增 6 个方向测试先在旧代码失败，其中 5 个因缺少 side API、1 个直接复现 BUY 入场失败后 SELL TP 被全局暂停；修复后目标 25 项通过。方向遥测断言也先失败再转为通过。Tiny 前 hotfix 全文件 119 项通过，实际 `daecf16` 镜像再次全文件 119 项通过。主分支 cherry-pick 为 `aeb4ca8`，保留 Tiny 自身预算隔离条件，全文件异步模式 404 项通过。
- 提交与部署：hotfix 提交 `daecf16`，镜像 `hummingbot/pmm-mister-loss-exit:v2.17.0-no-budget-direction-daecf16`。09:45 UTC 保留订单重建实盘，恢复引导补登记 2 笔；部署前 100 笔基线全部保留，缺失 0，对照时共 101 笔、新增 1。当前恢复 BLOCK=0，无 Tiny 配置或运行字段。独立进程验证 SELL 暂停时 BUY_PAUSED=False、SELL_PAUSED=True、方向字段 SELL。备份与快照位于 `/root/condor-backups/no-budget-direction/20261201T094538Z/`。
- 遗留问题：部署后当前启动周期尚无自然 `Cancel distant TP for no budget` 事件，方向行为已有单元和镜像证据，但仍需等待真实多方向预算场景继续观察；普通策略刷新和资金不足并未被移除。


## 2026-12-01：恢复错误撤销的 4 笔 BUY TP 并修复恢复预算误检

- 用户目标：恢复之前因全局 no-budget 方向缺陷而被错误撤销的 TP。
- 实际改动：逐笔核对 12 月 1 日 02:35–03:06 的预算撤销日志、历史/当前恢复记录和 Binance 订单。只有 4 个原 SELL Executor 仍能严格对应：AKHR（BUY 0.070 @717.23）、AWxe（0.140 @717.37）、HrM（0.070 @721.53）、FrVN（0.133 @758.59）。其他 Executor 已关闭或无法可靠对应，未恢复。使用新客户端订单 ID 创建 4 笔 LIMIT BUY，原订单均为 CANCELED 且零成交，恢复前无同价格开放 BUY，可用 USDT 充足，当前价不会穿价。
- 新发现：运行中的旧进程会覆盖手工恢复文件，首次映射未保留；改为保留订单停止后离线更新。随后数据库显示 4 个 Executor 以 `INSUFFICIENT_BALANCE` 退出而非普通刷新：`validate_sufficient_balance()` 在恢复时已成交 SELL 入场仍重新检查 ZEC 余额。新增测试先在旧代码失败后，加入“入场已完成且 TP 开放时跳过原始入场预算预检”的最小修复。原 Executor 同时设置 `recovery_adopted=true`，避免普通 PMM 刷新立即退休。
- 验证：新增预检测试 RED→GREEN；Tiny 前 hotfix 全文件 120 项通过，实际 `28e6df6` 镜像再次 120 项通过；主分支 cherry-pick `a203273` 后异步全文件 405 项通过。最终离线一次性写入 4 笔映射并合并 71 条其他开放订单接管记录，107 个开放订单 ID 全覆盖。10:27 UTC 启动后 4 笔 Binance 订单均 OPEN、零成交，恢复记录中的 4 个 owner 和 adopted=true 均持续存在，当前启动 BLOCK=0。
- 提交与部署：hotfix `28e6df6`，实盘镜像 `hummingbot/pmm-mister-loss-exit:v2.17.0-no-budget-direction-28e6df6`。最终订单 ID 为 `x-MG43PCSNBR51a7459d8b317baf8e06`、`x-MG43PCSNBR16fc421cfbb1e87e11d9`、`x-MG43PCSNBRcf38fb01d69bbc9cca03`、`x-MG43PCSNBRea1b03b42c1ccc5b35b1`。完整订单快照位于 `/root/condor-backups/no-budget-tp-restore/20261201T102604Z/`。
- 遗留问题：其他已关闭或无法对应的 TP 未恢复；4 笔恢复订单仍为 OPEN，不能称为成交或盈利。后续基线对照中有普通 BUY 成交和 SELL 策略撤单，不将其描述为全部订单原样冻结。


## 2026-12-01：检查 loss exit 是否存在同类预算方向问题

- 用户目标：检查 `loss_exit_trigger_pct=0.2`、激活延迟 3600 秒、冷却 1800 秒、offset 0.001 下，loss exit 是否有类似 no-budget 的方向问题。
- 实际改动：只读核对配置、恢复锁、近期日志和 Controller/Executor 代码，并在无网络隔离进程中复现平仓失败事件；未修改代码、配置、订单或容器。
- 新发现：最大浮亏优先和 Controller 单退出锁属于已确认设计，不是缺陷；激活刻意允许在预算暂停期间执行，活跃退出锁也会阻止 no-budget 选择同一 TP。当前恢复记录无锁，近期没有实际 loss exit 激活日志。另一处方向缺陷被确认：`process_order_failed_event()` 对所有失败统一传入 `side=self.config.side`，未区分原始入场单与 TP/close/loss exit 平仓单。
- 验证：隔离事件复现中，原始 SELL 入场对应 BUY 平仓，失败预算被记录为 SELL；原始 BUY 入场对应 SELL 平仓，失败预算被记录为 BUY。正确方向应分别为 BUY 和 SELL。该错误可能使方向化 no-budget 再次暂停或撤销错误一侧的订单。
- 提交与部署：仅更新项目记忆，无部署或重启。
- 遗留问题：应按失败订单身份确定方向：open_order 使用 config.side；take_profit/close/loss_exit 使用 close_order_side，并补充双向失败事件测试后再部署。


## 2026-12-01：修复并部署平仓失败预算方向

- 用户目标：立即修复 loss exit／TP 平仓失败方向误判并部署。
- 实际改动：`process_order_failed_event()` 先按订单身份判断方向：open_order 保持 config.side；take_profit_order、close_order 或 loss_exit_orders 使用 close_order_side，再调用 `note_no_budget`。主分支合并保留 `config.tiny is None` 的既有预算隔离。
- 新发现：主分支与 Tiny 前 hotfix 在该事件入口只有 Tiny 条件差异，修复可共用；无需改变 loss exit 激活、锁或冷却逻辑。
- 验证：新增 SELL 入场/BUY 退出、BUY 入场/SELL 退出和 TP 失败 3 项测试，均在旧代码失败后转为通过。Tiny 前 hotfix 全文件 123 项通过，实际 `f64317a` 镜像再次 123 项通过；主分支 `52ea7ca` 异步全文件 408 项通过。
- 提交与部署：hotfix `f64317a`，实盘镜像 `hummingbot/pmm-mister-loss-exit:v2.17.0-no-budget-direction-f64317a`。11:07 UTC 保留订单重建，恢复引导 adopted=0；部署前后均为 101 笔，缺失 0、新增 0。当前恢复 BLOCK=0，之前恢复的 4 笔 BUY TP 均保持 OPEN 和 adopted=true。备份位于 `/root/condor-backups/loss-exit-side-fix/20261201T110724Z/`。
- 遗留问题：当前启动周期尚未自然出现平仓失败事件，方向行为由双向事件测试和实际镜像验证；普通市场成交与策略刷新仍继续。


## 2026-12-01：检查 Condor 看不到买单的问题

- 用户目标：检查 Bot 状态以及为什么看不到买单。
- 实际改动：只读直查 Binance 开放订单、余额、配置、恢复日志和 Executor 订单归属；未修改订单、配置或容器。
- 新发现：Binance 实际有 23 笔 BUY OPEN，但最高 BUY 836.73 属于 sell_0 的 TP，其他多数是 adopted 历史单，并非当前盘口入场。可用 USDT 约 7142，价格约 851.80，BUY 不是资金不足。当前启动恢复 BLOCK=0。最近新 BUY 为 11:35 UTC，后续存在成交或策略撤单。
- 验证：按当前价计算 L1 新 BUY 约 849.41，其 TP 约 856.72；已有 SELL 858.86 距离约 0.2498%，小于 `tp_order_distance_tolerance_pct=0.003`，因此 L1 被预期 TP 同向检查过滤。L2 的对应距离约 0.836%，不被该规则过滤，但实时档位条件未读取，不能宣称已定位到另一参数。近期 SELL 侧仍有 ZEC 不足错误，方向修复后不能据此推断 BUY 被暂停。
- 提交与部署：仅更新项目记忆，无部署或重启。
- 遗留问题：Condor 展示与 Binance 实际订单需要区分；若需继续定位 L2，应读取 Controller 实时 `levels_to_execute` 和 `blocking_conditions`，而不是盲目调整预算或重启。


## 2026-12-01：核对老卖单撤销后成交与新 TP 状态

- 用户目标：确认 no-budget 导致 TP 不生成时，手动撤销老卖单是否使其以现价成交。
- 实际改动：只读直查 Binance allOrders、myTrades、开放订单、余额和 Bot 日志；未修改订单、配置或容器。
- 新发现：撤单不会变成市价成交。老限价卖单若已穿过盘口，可在撤单完成前先成交；未成交订单则应以 CANCELED、零成交结束。no-budget 期间仍有部分新 SELL/TP 创建成功，也有 -2010 失败，不是所有 TP 都停止。
- 验证：老 SELL 854.58×0.059 和 855.24×0.060 均在 12:20:19 UTC FILLED；实际 myTrades 价格分别为 854.58 和 855.24，证明按原限价成交而非撤单改市价。12:28:58 新 SELL 851.30×0.119 创建成功。快照时价格 850.49、可用 ZEC 0.019918，开放订单 26 BUY、62 SELL。
- 提交与部署：仅更新项目记忆，无部署或重启。
- 遗留问题：当前可用 ZEC 很低，其他新 TP 仍可能因余额不足失败；不能仅凭创建日志认定新 TP 已成交。


## 2026-12-04：修复 loss exit 重复快照导致停止新挂单

- 用户目标：检查 Bot 没有新 BUY/SELL 并修复。
- 实际改动：只读定位后扩展 `ExecutorRuntimeRestorer.snapshot()` 去重：TP/close 别名之外，loss_exit_orders 也不再重复序列化同一客户端订单 ID。主分支合并保留 Tiny 的 include_fills 和其他恢复元数据。
- 新发现：15:30:11 UTC 一笔 BUY 平仓完成后，`take_profit_order` 与 `loss_exit_orders` 同时包含同一订单，保存快照触发 `duplicate order id` 并使 Controller BLOCKED。磁盘保留最后有效快照，因此无需清空恢复数据。
- 验证：真实场景测试要求 loss_exit_orders 中不再保留重复别名且通过 `validate_recovery_payload`，在旧代码失败后转为通过。hotfix 全文件 123 项通过，实际 `c00f90d` 镜像再次 123 项通过；主分支 `8e58afd` 异步全文件 408 项通过。
- 提交与部署：hotfix `c00f90d`，实盘镜像 `v2.17.0-no-budget-direction-c00f90d`。02:16 UTC 保留订单重建，接管引导补登记 14 笔；44 笔基线全部保留，缺失 0、新增 0。当前恢复 BLOCK=0，02:16:34 已重新创建多笔 BUY 和 SELL。备份位于 `/root/condor-backups/loss-exit-snapshot-dedup/20261204T021547Z/`。
- 遗留问题：继续观察后续平仓完成后的快照和订单恢复，不能将新订单创建视为已成交。


## 2026-12-04：按交易所终态清理已完成 loss exit 记录

- 用户目标：首次去重修复后仍没有新买卖单，继续定位并修复。
- 实际改动：恢复时读取 loss exit 记录中的 active_order_id，并逐笔直查交易所；只有 FILLED/CANCELED/FAILED 才进入终态集合。本地 Executor 无开放退出单、无锁且无需对账时，允许清理已完成或已回到 WATCHING/ACTIVATION_WAIT/ELIGIBLE 的记录。UNKNOWN、开放退出、锁和对账要求继续保留阻塞。主分支合并保留 Tiny 恢复调用。
- 新发现：35d5e81 前的 `unfinished_records()` 只看本地快照且要求 active_order_id=None。当前记录指向的 BUY 退出单 `x-MG43PCSNBZCUT661bc6f36857509ca` 实际已 FILLED，但 Executor 最后快照为 ELIGIBLE，导致每次启动持续报告 Unfinished loss exit record 并过滤新挂单。交易所现有 44 笔订单只是旧单残留。
- 验证：新增 active_order_id=FILLED、Executor=ELIGIBLE 的恢复测试在旧代码失败后转为通过。hotfix 全文件 124 项通过，实际 `35d5e81` 镜像再次 124 项通过；主分支 `35f52e3` 异步全文件 409 项通过。
- 提交与部署：hotfix `35d5e81`，实盘镜像 `v2.17.0-no-budget-direction-35d5e81`。04:26 UTC 保留订单重建，接管引导 adopted=0；目标旧记录已删除，当前恢复 BLOCK=0、unfinished 警告=0，04:26:54–55 重新创建多笔 BUY 和 SELL。对照时 44 笔基线中 42 笔仍在，2 笔 BUY 均 CANCELED 且零成交，另有 18 笔新增，总计 60 笔。备份位于 `/root/condor-backups/loss-exit-terminal-fix/20261204T042600Z/`。
- 遗留问题：继续观察新订单后续成交、快照保存和下一次恢复；不能把新创建订单称为成交。
