# Paper Order Recovery Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 为隔离 `binance_paper_trade` 增加经过 SQLite 交叉核对的安全恢复，并在崩溃后正确续挂 Tiny TP。

**Architecture:** 新增 PaperOrderRecoveryAdapter，从当前 Bot 的 SQLite 和恢复 JSON 构造一致的 RecoveredOrderSnapshot。Controller 只在该连接器选择新适配器；ExecutorRuntimeRestorer 对 Paper 已消失订单做最小续挂处理，真实 Binance 分支不变。

**Tech Stack:** Python 3.13、asyncio、sqlite3、Pydantic、pytest、Hummingbot 2.17.0、Docker。

## Global Constraints

- 仅支持 `binance_paper_trade`；真实 `binance` 继续使用 BinanceOrderRecoveryAdapter。
- 快照与 SQLite 不一致、缺少 Created、出现额外 trade ID 或未知状态时 BLOCK，不创建新订单。
- Paper 进程消失后的 OPEN/PARTIALLY_FILLED 订单按 CANCELED 恢复，不假装旧订单仍在。
- Tiny TP 只续挂剩余数量，保留历史成交和费用；不得使用市价单或强制篡改终态。
- 不修改实盘配置、订单或容器，不启用实盘 Tiny。
- 每个生产改动必须先有预期失败的测试；完成后独立审查和全文件回归。

---

### Task 1: Paper SQLite 恢复适配器

**Files:**
- Create: `hummingbot/connector/exchange/paper_trade/paper_order_recovery.py`
- Create: `tests/paper_order_recovery_regression.py`
- Modify: `Dockerfile`

**Interfaces:**
- Consumes: 恢复 payload 的 `executors`；当前 Bot SQLite 的 `OrderStatus(order_id,status,timestamp)` 与 `TradeFill(order_id,exchange_trade_id)`。
- Produces: `PaperOrderRecoveryAdapter(payload: dict, db_path: Path)` 和 `async fetch_order_snapshot(client_order_id: str) -> RecoveredOrderSnapshot`。

- [ ] **Step 1: 写 OPEN 与 FILLED 转换的失败测试**

用临时 SQLite 建立真实 OrderStatus/TradeFill 表，并以合法恢复记录调用适配器：

```python
async def test_open_paper_order_recovers_as_cancelled_after_process_loss():
    payload = payload_with_order(status="OPEN", filled_amount="0")
    db = paper_db([("BuyOrderCreated", 1000)])
    adapter = PaperOrderRecoveryAdapter(payload, db)
    snapshot = await adapter.fetch_order_snapshot("buy-order")
    assert snapshot.status == "CANCELED"
    assert snapshot.original_amount == Decimal("1")
    assert snapshot.filled_amount == Decimal("0")


async def test_filled_paper_order_remains_filled():
    payload = payload_with_order(status="FILLED", filled_amount="1", trade_ids=["fill-1"])
    db = paper_db([("BuyOrderCreated", 1000), ("OrderFilled", 1001),
                   ("BuyOrderCompleted", 1002)], trade_ids=["fill-1"])
    snapshot = await PaperOrderRecoveryAdapter(payload, db).fetch_order_snapshot("buy-order")
    assert snapshot.status == "FILLED"
```

- [ ] **Step 2: 运行测试确认 RED**

Run: `python -m pytest tests/paper_order_recovery_regression.py -q --asyncio-mode=auto -p no:cacheprovider`
Expected: 模块或类不存在导致 FAIL；不得把导入环境缺少已编译 Hummingbot 当作 RED。

- [ ] **Step 3: 实现最小适配器**

```python
class PaperOrderRecoveryAdapter:
    def __init__(self, payload: dict, db_path: Path):
        self._records = {
            order["client_order_id"]: order
            for executor in payload["executors"]
            for order in paper_live_orders(executor)
        }
        self._statuses, self._trade_ids = self._read_events(db_path)

    async def fetch_order_snapshot(self, client_order_id: str) -> RecoveredOrderSnapshot:
        record = self._records[client_order_id]
        status = self._consistent_status(record, self._statuses[client_order_id])
        return recovered_snapshot_from_record(record, status, self._updated_at(client_order_id))
```

实现时用参数化 SQL、只读 URI 和同一连接读取全部目标订单。`paper_live_orders()` 只返回 open/take_profit/close 与 loss_exit_orders，不包含历史 Tiny 退出。构造函数对缺少 DB、缺少目标订单 Created、SQL 错误抛出 ValueError。

- [ ] **Step 4: 补部分成交、CANCELED 和阻断测试**

```python
async def test_partial_paper_order_preserves_fill_and_becomes_cancelled():
    payload = payload_with_order(status="PARTIALLY_FILLED", filled_amount="0.4", trade_ids=["fill-1"])
    db = paper_db([("BuyOrderCreated", 1000), ("OrderFilled", 1001)], trade_ids=["fill-1"])
    snapshot = await PaperOrderRecoveryAdapter(payload, db).fetch_order_snapshot("buy-order")
    assert snapshot.status == "CANCELED"
    assert snapshot.filled_amount == Decimal("0.4")
    assert snapshot.remaining_amount == Decimal("0.6")


async def test_new_database_trade_after_snapshot_blocks_recovery():
    payload = payload_with_order(status="PARTIALLY_FILLED", filled_amount="0.4", trade_ids=["fill-1"])
    db = paper_db([("BuyOrderCreated", 1000), ("OrderFilled", 1001)], trade_ids=["fill-1", "fill-2"])
    with pytest.raises(ValueError, match="trade"):
        await PaperOrderRecoveryAdapter(payload, db).fetch_order_snapshot("buy-order")


async def test_completed_order_disguised_as_open_blocks_recovery():
    payload = payload_with_order(status="OPEN", filled_amount="0")
    db = paper_db([("BuyOrderCreated", 1000), ("OrderFilled", 1001),
                   ("BuyOrderCompleted", 1002)], trade_ids=["fill-1"])
    with pytest.raises(ValueError, match="state"):
        await PaperOrderRecoveryAdapter(payload, db).fetch_order_snapshot("buy-order")
```

另覆盖缺少 Created、未知 OrderStatus、缺失订单 ID、CANCELED 正常恢复。每个新行为先运行看到预期 RED，再写最小代码到 GREEN。

- [ ] **Step 5: 将新适配器加入镜像并回归**

Dockerfile 增加：

```dockerfile
COPY hummingbot/connector/exchange/paper_trade/paper_order_recovery.py hummingbot/connector/exchange/paper_trade/paper_order_recovery.py
```

并在现有 `RUN python -m py_compile` 列表加入该文件。

Run: `python -m pytest tests/paper_order_recovery_regression.py tests/recovery_coordinator_regression.py -q --asyncio-mode=auto -p no:cacheprovider`
Expected: 全部 PASS、退出码 0。

- [ ] **Step 6: 提交适配器**

```bash
git add hummingbot/connector/exchange/paper_trade/paper_order_recovery.py tests/paper_order_recovery_regression.py Dockerfile
git commit -m "feat: add Paper order recovery adapter"
```

### Task 2: Controller 接入和 Paper/Tiny 续挂

**Files:**
- Modify: `controllers/generic/pmm_mister_loss_exit.py`
- Modify: `hummingbot/strategy_v2/executors/position_executor/recovery.py`
- Modify: `tests/paper_order_recovery_regression.py`
- Modify: `tests/paper_tiny_cycle_regression.py`

**Interfaces:**
- Consumes: `PaperOrderRecoveryAdapter(payload, db_path)`；现有 `ExecutorRuntimeRestorer.restore(executor, record, snapshots)`。
- Produces: Paper 恢复后的原 Executor 状态；Tiny 取消 TP 进入现有 `control_take_profit()` 续挂，真实 Binance 不变。

- [ ] **Step 1: 写 Controller 数据库选择和恢复失败测试**

```python
def test_paper_controller_uses_current_bot_database(monkeypatch, tmp_path):
    controller, store = paper_controller_with_store(tmp_path, monkeypatch)
    write_bot_meta(tmp_path, {"db_path": str(tmp_path / "current.sqlite")})
    adapter = controller._recovery_coordinator.adapter_factory()
    assert isinstance(adapter, PaperOrderRecoveryAdapter)
    assert adapter.db_path == tmp_path / "current.sqlite"


def test_paper_controller_does_not_guess_a_database(monkeypatch, tmp_path):
    controller, store = paper_controller_with_store(tmp_path, monkeypatch)
    write_bot_meta(tmp_path, {})
    with pytest.raises(ValueError, match="db_path"):
        controller._recovery_coordinator.adapter_factory()
```

测试辅助函数 `paper_controller_with_store()` 构造真实 Controller 和带一条合法记录的 store；`write_bot_meta()` 只写当前测试的 meta.json。不得用目录扫描代替元数据。

在 `adapter_factory()` 中仅对 `binance_paper_trade` 读取 `data/bot/meta.json` 的 `db_path`，调用 `store.load()` 并构造适配器；错误由现有 `_prepare_recovery_actions()` 捕获并 BLOCK。真实 Binance 原代码保持原样。

- [ ] **Step 2: 写 Paper 未成交入场与 Tiny TP 续挂失败测试**

```python
def test_paper_cancelled_unfilled_entry_can_be_recreated():
    executor, record, snapshots = paper_restore_case(open_status="CANCELED", open_filled="0")
    ExecutorRuntimeRestorer.restore(executor, record, snapshots)
    assert executor._open_order is None


def test_paper_cancelled_tiny_tp_renews_only_remaining_amount():
    executor, record, snapshots = paper_restore_case(
        tiny=True, entry_net_filled="1", tp_status="CANCELED", tp_filled="0.25"
    )
    ExecutorRuntimeRestorer.restore(executor, record, snapshots)
    assert executor._take_profit_limit_order is None
    assert executor._failed_orders[-1].executed_amount_base == Decimal("0.25")
    assert executor.status == RunnableStatus.RUNNING
    executor.control_take_profit()
    assert executor._take_profit_limit_order.order.amount == Decimal("0.75")
```

同时覆盖部分成交入场不重新加入场、FILLED TP 不续挂、真实 Binance CANCELED TP 仍走既有 POSITION_HOLD。

- [ ] **Step 3: 运行新测试确认 RED**

Run: `python -m pytest tests/paper_order_recovery_regression.py tests/paper_tiny_cycle_regression.py -q --asyncio-mode=auto -p no:cacheprovider`
Expected: 新测试因当前 POSITION_HOLD、open tracked 未清空或适配器不支持而 FAIL。

- [ ] **Step 4: 实现最小恢复续挂**

在 `ExecutorRuntimeRestorer.restore()` 完成现有 Tiny ledger 恢复后执行 Paper 专用规则：

```python
if executor._is_paper_trade() and open_record is not None:
    open_snapshot = snapshots[open_record["client_order_id"]]
    if (open_snapshot.status == "CANCELED"
            and executor._open_order is not None
            and executor._open_order.executed_amount_base == 0):
        executor._open_order = None

if executor._is_paper_trade() and executor.config.tiny is not None and tp_record is not None:
    tp_snapshot = snapshots[tp_record["client_order_id"]]
    if (tp_snapshot.status == "CANCELED" and executor._tiny_entry_finished
            and executor._tiny_filled_amount > 0 and not executor._tiny_merge_pending
            and not executor._tiny_merge_reconciliation_required):
        executor._failed_orders.append(restored_tiny_tp)
        executor._take_profit_limit_order = None
        executor._close_order = None
        executor.close_type = None
        executor.close_timestamp = None
        executor._status = RunnableStatus.RUNNING
```

`restored_tiny_tp` 必须来自 TP 分支已经恢复的 tracked 对象，包含旧 fills 和 aggregate baseline；不得构造空订单。若当前对象无法取得或数量不守恒，抛 RecoveryBlocked。不得把该分支应用于非 Paper 或合并中的 Executor。

- [ ] **Step 5: 运行恢复和 Tiny 回归**

Run: `python -m pytest tests/paper_order_recovery_regression.py tests/paper_tiny_cycle_regression.py tests/tiny_recovery_regression.py tests/tiny_recovery_wave_3_regression.py tests/tiny_recovery_wave_4_regression.py tests/tiny_recovery_wave_5_regression.py -q --asyncio-mode=auto -p no:cacheprovider`
Expected: 全部 PASS、退出码 0。

- [ ] **Step 6: 独立审查并提交**

审查状态冲突、额外成交、部分 TP 数量、真实 Binance 不变和 READY 前不续挂。修正所有 Critical/Important 后：

```bash
git add controllers/generic/pmm_mister_loss_exit.py hummingbot/strategy_v2/executors/position_executor/recovery.py tests/paper_order_recovery_regression.py tests/paper_tiny_cycle_regression.py
git commit -m "fix: restore vanished Paper Tiny orders safely"
```

### Task 3: 镜像回归与真实公共行情验收

**Files:**
- Modify: `.agents/skills/condor-pmm-mister-ops/references/current-state.md`
- Modify: `.agents/skills/condor-pmm-mister-ops/references/operations-log.md`
- Modify: `.superpowers/sdd/progress.md`

**Interfaces:**
- Consumes: Task 1/2 的最终提交和 Dockerfile。
- Produces: 带提交的验证镜像、真实 Paper 日志证据、更新后的 Draft PR 和项目记忆。

- [ ] **Step 1: 从最终 HEAD 归档构建唯一标签**

```bash
git archive --format=tar.gz --output=release/tiny-paper-recovery-<sha>.tar.gz HEAD
# 将归档传至服务器独立构建目录；COMMIT 与标签都使用同一 <sha>。
docker build --build-arg COMMIT=<sha> -t hummingbot/pmm-mister-loss-exit:v2.17.0-tiny-paper-recovery-<sha> .
```

- [ ] **Step 2: 显式运行全部测试文件**

Run: 在新镜像内运行 `git ls-files 'tests/*.py'` 列出的每一个文件，使用 `--asyncio-mode=auto -p no:cacheprovider`。
Expected: 退出码 0；记录准确 passed 数量，不把警告当作失败，也不沿用上次 326。

- [ ] **Step 3: 启动全新 Paper 实例并等待开放 Tiny TP**

使用 LIMIT、独立模拟余额、禁用 MQTT、无诊断挂载，设置 `HBOT_SKIP_ORDER_CANCELLATION_ON_SHUTDOWN=true`。确认真实公共行情 healthy，出现 Tiny 入场成交和限价 TP 后才继续。

- [ ] **Step 4: SIGKILL 崩溃恢复**

保存恢复 JSON、订单 ID 和日志行号，执行 `docker kill --signal KILL` 后 `docker start`。断言：无恢复 BLOCK、无 MARKET Created、原 Tiny 周期继续、旧订单 ID 不冒充开放订单、仅续挂一个剩余数量正确的 LIMIT TP。若 DB 有快照外事件，预期 BLOCK 且新增订单为 0，不得清库掩盖。

- [ ] **Step 5: 验证 TP 完成和自然合并机会**

等待续挂 TP 成交并核对冷却与新 L1 代次。继续观察父 L1 已成交且 Tiny TP 超出新 L1 范围的场景；若发生，核对 Prepare/Merge/Finalize、原 L1 TP 价格不变、只合并剩余数量及重启不重复。未自然发生则明确记录未验证，不修改数据库或实盘订单制造结果。

- [ ] **Step 6: 停止隔离实例并更新记录**

停止 Paper 容器，保留 conf/data/logs 卷。更新 current-state、operations-log 和 progress，写明所有已观察与未观察场景；提交、推送功能分支、更新 Draft PR，并将最终提交快进合并到本地 main。不得启用实盘 Tiny。
