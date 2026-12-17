# Gyra (GA-Hub) v1.5.0 架构治理与运行期隔离实施方案（Wave 5 – Wave 8）

- **状态**：🟡 部分完成（Wave 5 已落地并通过跨引擎饱和隔离、单飞合并、OpenAPI 契约与阻塞路由回归验证；Wave 6–8 待执行；基线 `7bdd9ce`，2026-12-16）
- **决策来源**：2026-12-16 全仓架构与源码初审 + GPT 定量隔离实验复核 + 源码二次逐行校准合并定稿。
- **关联规范**：所有涉及桌面打包与构建守卫的验证均严格遵守 [`AGENTS.md`](../../AGENTS.md) 与 [`docs/BUILD.md`](../BUILD.md)；待办总入口仍以 [`TODO_REMAINING.md`](./TODO_REMAINING.md) 为准。

---

## 1. 背景与定量基线

上一阶段（Wave 1 – Wave 4，见 [`resource-optimization-plan-20261127.md`](./resource-optimization-plan-20261127.md)）已完成前后端常驻资源降载、纯 Python `message_presentation` 移植与 `--onedir` + Rust 绿色更新体系。

随着 **Antigravity (Agy) ACP** 从附加功能演进为独立大型子系统（后端 `agy_*`/`anti_*` 共 24+ 模块约 1.25 MB，前端 `AgyConversation.tsx` 2,469 行、`AntiChat.test.tsx` 8,047 行），当前核心矛盾已从“静态资源体积与空载轮询”转向 **“跨引擎运行期隔离、共享状态所有权治理与可持续重构测试基座”**。

### 1.1 已复现与实测核实的定量基线（基线 `7bdd9ce`）

| 评估项 | 实测数据 / 代码事实 | 结论与优先级定级 |
|---|---|---|
| **跨引擎线程池饥饿** | `server/main.py:272-277` 设 asyncio 默认池 `8` 线程、AnyIO 限制器 `12` 令牌；`routes/anti.py` 含 `60` 个同步 `def` 路由。当 `12` 路慢请求（模拟 300ms）占满 AnyIO 令牌时，异步路由 `GET /api/sessions` 因同步依赖 `_request_lifecycle` 抢不到令牌，响应从 **4.52 ms** 恶化至 **311.56 ms**；将依赖改为 `async def` 后恢复至 **1.56 ms** | **真瓶颈（P0）**：立即实施三车道隔离与异步依赖改造 |
| **SQLite 短连接开销** | 空库 `AntiSessions.connect()` 每次建连+关闭中位 **1.07 ms**（P95 **1.30 ms**），已有连接保持打开再建短连接 **0.48 ms**，同连接连续点查 **0.0036 ms**；`_initialized_dbs` 已按 `ctime_ns` 保证 Schema 初始化仅跑 1 次 | **中等瓶颈（P1/P2）**：先统一事务边界与单业务操作内连接复用，**不引入** `threading.local()` 永久长连接 |
| **JSON 侧车写放大** | `SessionMetadataStore.touch()` 全量原子重写：10 会话 **1.10 ms**、100 会话 **1.52 ms**、1,000 会话 **6.90 ms**（P95 **11.46 ms**）、3,000 会话 **20.05 ms**（P95 **35.50 ms**）；仅在消息活动/元数据变更时触发，非逐 delta 触发 | **规模相关（P2）**：百级会话无需动；破千条会话再按幂等备份方案迁 `sessions.json` 至 SQLite，绝不混入 GA 原生正文归档 |
| **`AntiSessions` 状态分裂** | `anti_engine.py:83-105` 使用 10+ 个类级可变容器跨实例共享（`main.py:467` 启动恢复临时实例 vs `routes/anti.py:108` 单例）；`_SESSION_CACHE_MAX = 256`（L103）全仓零引用，`_session_checklists` / `_session_contexts` 未做容量淘汰 | **高架构风险（P1）**：先收归 `AppServices` 统一生命周期，严格分离确定生命周期的活跃态与可淘汰缓存 |

---

## 2. 动手前必须遵守的 5 条源码级避坑约束

在二次核查源码中确认了以下 5 个隐蔽约束，实施各波次时**不得违背**：

1. **Singleflight 必须在 asyncio 事件循环层合并，禁止在工作线程内阻塞等待**：
   - 现状：`server/services/agy_usage.py:847-880` 的 `probe_account_usage` 已实现 `_usage_probe_inflight` 单飞合并，但 Follower 是在工作线程内同步执行 `threading.Event.wait(timeout=42.0)`。若直接搬进 3 线程慢执行器，3 个并发 Follower 仍会把慢池睡满。
   - 约束：路由层改 `async def`，在事件循环内用 `asyncio.Future` 按 `(operation, profile_id)` 合并在途探测/同步请求，确保同一时刻同账号只占 1 个慢工作线程。
2. **错误码必须沿用 `error_mapping.py` 的嵌套 `detail` 信封，禁止发明顶层 `code` 方言**：
   - 现状：`server/error_mapping.py:62-64` 与 `server/routes/sessions.py:122` 统一输出 `{"detail": {"code": "...", "detail": "...", ...}}`，前端 `webui/src/utils/errors.ts` 有专门单测锁定嵌套 `detail` 解析优先级。
   - 约束：`AntiError` 增加可选 `code` 与上下文字段后，统一接入 `error_mapping.py` 的 `@app.exception_handler(AntiError)` 输出嵌套信封，并核查前端 `AntiChat` 对 `err.body?.detail` 的类型兼容。
3. **控制指令必须走独立快车道，慢任务池前必须加有界准入闸门**：
   - 现状：`ThreadPoolExecutor(max_workers=3)` 默认等待队列无界；`routes/anti.py` 的 `cancel`（L714）、`approve`（L759）、`decide_session_approval`（L753）目前仍是同步 `def`。
   - 约束：停止与审批端点升为 `async def` 快车道；慢执行器前置有界 `asyncio.Semaphore`（如并发执行 3 + 排队上限 3，等待超时 2–3 秒即快速抛出 `503 agy_service_busy`）。
4. **活跃运行状态严禁放入 LRU 缓存**：
   - 约束：`_local_runs`、`_cancel_requested`、尚未落盘的 `_live_events` 及等待用户审批的状态必须由运行结束/取消的确定生命周期释放，绝不可按容量淘汰；仅已完成会话的上下文快照、可从 DB 重建的 Checklist 与 Artifact 列表缓存放入有界 LRU `SessionCache`。
5. **未来拆分子包时必须同步两处构建硬编码**：
   - 现状：`desktop/build_sidecar.py:96` 已含 `--collect-submodules server`，但 `pyproject.toml:35` 手工固定了 `packages = ["server", "server.routes", "server.services"]`，且 `desktop/build_sidecar.py:67` 硬编码校验 `server/services/agy_pricing_catalog.json`。
   - 约束：任何 `server/services/agy/` 子包化动作必须同步更新 `pyproject.toml` 包列表、保持资源路径契约，并保留 `AntiSessions` 兼容门面以防击穿既有 `tests/test_anti*.py` 的 `monkeypatch` 目标。

---

## 3. 分波次实施路线（Wave 5 – Wave 8）

### Wave 5（P0）：跨引擎响应隔离与控制快车道

**目标**：无论 Agy 侧处于网关重启、CLI 额度超时还是模型同步饱和状态，GA 会话切换/聊天以及 Agy 停止/审批控制均毫秒级响应。

1. **消除纯内存同步 `Depends` 的 AnyIO 令牌消耗**：
   - 将以下 4 个零 I/O 依赖函数由 `def` 改为 `async def`：
     - `server/routes/sessions.py:95` `_request_lifecycle`
     - `server/routes/conversations.py:131` `_request_lifecycle`
     - `server/routes/tasks.py:24` `_task_service`
     - `server/desktop_auth.py:7` `require_desktop_instance`
2. **建立受 `AppServices` 托管的 `agy_slow_executor` 与异步准入层**：
   - 在 `AppServices`（`server/services/app_services.py`）中创建并托管生命周期绑定的 `ThreadPoolExecutor(max_workers=3, thread_name_prefix="gahub-agy-slow")`，在 `shutdown_all()` / lifespan 退出时优雅回收。
   - 封装异步慢任务调度器（含事件循环级 `asyncio.Future` Singleflight 合并 + 有界队列信号量 + 等待超时转 `503 agy_service_busy`）。
   - 将 `routes/anti.py` 中的重型外部子进程/探测端点（`/start`、`/stop`、`/restart`、`/acp/discover`、`/account-usage`、`/models/sync`、`/profiles/{id}/login*`）迁移至该异步调度器。
3. **保护停止与审批控制快车道**：
   - 将 `routes/anti.py` 中的 `cancel`、`approve`、`decide_session_approval`、`daemon_logs` 升级为 `async def`，内存取消标记与进程中断信号不经过慢队列，短平快 SQLite 更新走常规 I/O 执行器。
4. **验收门禁**：
   - 新增跨引擎饱和回归单测：在 12 路模拟慢请求并发占满场景下，断言 `GET /api/sessions` 与 Agy `cancel` 延迟小于 50 ms，且慢池超限时确定性返回 `503`。

---

### Wave 6（P1）：测试四级分流、状态收权与结构化错误码

**目标**：建立安全重构护栏，消除 `AntiSessions` 多实例隐式共享类状态隐患，统一前后端机器错误语义。

1. **建立 L0–L3 四级测试体系（重构前置基座）**：
   - 在 `pyproject.toml` 注册 marker：
     - `L0/L1`（默认纯 Hub 单测与临时目录 API 测试，零外部仓库与前端产物依赖）；
     - `requires_ga`（`L2`：依赖本地 `GA_ROOT` / `../GA` 的跨仓桥接测试，如 `test_paired_repo_contract.py`、`test_ga_boundary_contract.py`）；
     - `requires_webui_dist`（`L3`：依赖 `webui/dist` 或冻结产物的冒烟测试，如 `test_backend_api_smoke.py:138`）。
   - 治理十余个 L2 测试文件的顶层 GA 导入：无 `GA_ROOT` 时默认自动 skip L2（开发态秒级跑完 L0+L1）；在 `check.bat`、`check.sh` 与 `scripts/build_all.py --full` 中开启严格模式（缺失 `GA_ROOT` 或 `webui/dist` 仍直接报错失败，不降低发布门禁）。
2. **`AntiSessions` 生命周期收归 `AppServices` 并拆离活跃态与缓存态**：
   - 在 `AppServices` 中构建应用级唯一 `AgyServices` / `AntiSessions` 实例，供 `server/main.py:467` 启动孤儿恢复与 `routes/anti.py` 共同注入使用，淘汰路由私有 `_SESSIONS_SINGLETON`（保留测试注入钩子）。
   - 将原类级可变字典拆分为两个职责清晰的对象：
     - `RunRegistry`：持有活跃运行、取消标记、未落盘事件流与审批上下文（仅随运行终态确定性清理）；
     - `SessionCache`：持有已完成会话的上下文快照、Checklist 缓存与 Artifact 列表缓存，正式启用 `_SESSION_CACHE_MAX = 256` 的 `OrderedDict` LRU 淘汰。
3. **渐进接入结构化机器错误码**：
   - 为 `AntiError` 扩展 `code: str | None = None`、`retryable: bool | None = None`、`retry_after: int | None = None`，首批覆盖 `agy_quota_exhausted`、`agy_rate_limited`、`agy_profile_unavailable`、`agy_runtime_not_ready`、`agy_run_active`、`agy_session_not_found`、`agy_probe_timeout`、`agy_service_busy`。
   - 接入 `server/error_mapping.py` 输出标准嵌套 `detail` 结构，同步更新 OpenAPI 快照（`scripts/export_openapi.py`）与前端生成类型（`npm --prefix webui run api:generate`）。

---

### Wave 7（P1/P2）：前后端渲染边界与领域门面渐进解耦

**目标**：在不产生破坏性大搬家 diff 的前提下，缩小高频改动的回归半径与长会话重绘开销。

1. **前端 `AgyConversation.tsx` 状态就近下沉（Colocation）与测试拆分**：
   - 先抽取共享测试夹具，将 `webui/src/pages/AntiChat.test.tsx`（8,047 行）按会话管理、流式消息、审批/队列、模型与配额拆分为独立测试文件。
   - 按渲染频率拆分 `AgyConversation.tsx`（2,469 行）为独立子组件边界：`AgyConversationHeader`、`AgyMessageViewport`、`AgyRunStatus`（隔离心跳与停止倒计时高频 state）、`AgyQueuePanel`（隔离排队编辑与插队）、`AgyComposer`。
   - 使用 React Profiler 对长会话样本做前后对比，确保输入框打字、停止倒计时跳秒与流式增量期间，已完成的历史 `AgyTurnCard` 不发生重渲染。
2. **后端 `AntiSessions` 兼容门面化与 WS 流控下沉**：
   - 保持 `AntiSessions` 类名与公开方法签名作为兼容门面，按依赖最少优先原则逐步将持久化查询（`SessionRepository`）、队列编排（`PromptQueue`）委托给独立组件；若新增子包同步更新 `pyproject.toml`。
   - 将 `server/routes/sessions.py:750-930` 中的 UTF-16 delta 帧编码与 compact 60ms 节流推送逻辑抽离至 `server/services/session_ws_streamer.py`，保持线上 WS 协议帧逐字节不变。

---

### Wave 8（P2/P3）：SQLite 访问层统一、存储评估与桌面壳按需演进

**目标**：支撑上千会话规模与超长周期驻留运行。

1. **统一 `AntiSessions` 与 `AgyLedger` 的 SQLite 访问边界**：
   - 对齐 `busy_timeout`（统一 15000ms）、`WAL` 与 `synchronous=NORMAL` 配置；通过显式上下文管理器实现“单次业务操作内复用同一连接”（请求结束即归还关闭，不跨线程常驻持有）。
   - 引入 `PRAGMA user_version` 版本迁移表，替代历史字段逐一探测与全表扫描回填。
2. **按规模决策 `sessions.json` 迁移与长跑基线监控**：
   - 建立 1,000 会话元数据更新 P50/P95、长跑句柄数/线程数/RSS 及退出零残留回归基线。
   - 仅当目标用户场景常态突破千级会话时，按“写前备份 + 幂等导入 + 字段行数校验 + 失败自动回退”方案将 `sessions.json` 迁入 Hub SQLite；`config.json` 等低频配置保持 JSON，GA 原生归档保持原真源不动。
3. **Tauri `src-tauri/src/main.rs` 随功能演进低风险拆分**：
   - 不做纯格式搬家；后续触及桌面端功能时，优先提取无句柄所有权转移的纯逻辑模块（如 `update_redirect.rs`、`lifecycle.rs`），每次拆分均通过 `python scripts\build_all.py --full` 全链路产物守卫与进程退出自检。

---

## 4. 每次波次提交前的统一验证清单

```cmd
:: 1. 前端单测 + 类型检查 + OpenAPI 契约一致性 + 生产构建
npm --prefix webui test -- --run
npm --prefix webui run lint
npm --prefix webui run api:check
npm --prefix webui run build

:: 2. 后端全量契约与回归测试
python -m pytest tests -q

:: 3. 涉及桌面端或打包路径改动时，退出运行中实例后执行唯一构建入口
python scripts\build_all.py --full
```
