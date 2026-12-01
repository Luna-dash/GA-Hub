# AgyChat 全链路审查交接文档（2026-12-01）

## 1. 基线与前置上下文

- **仓库**：`d:\study\GA-Hub`（分支 `main`，审查基线 commit：`42e135e` / `v1.3.8`）
- **已完成并合入的前置治理（无需重复实施）**：
  - `0db00f5`：权限模型治理（移除不纯粹的 `auto` 模式，收敛为 4 套执行/审批策略 + SQLite 迁移；`full-access` 独立 `--dangerously-skip-permissions` worker；并发 FIFO `ApprovalBroker`；子代理 `<child_cid>:<call_id>` 解析；`settings.json` 白名单写入）。
  - `e90c200`：递归 `SubagentSessionTracker`、两阶段 `handoff_pending -> SQLite finalize -> arm_watch_wakeup()`、8 路径保护守卫、`AntiSessions` 进程级单例。
  - `0b81d07` / `3e9836b`：统一 `ProcessSupervisor` 与 Windows Job Object 零逃逸收口、`GET /api/system/processes` 与 AST 契约测试。
  - `ee38257` / `c86002d`：`AntiSubagentStrip`、运行中子代理停止二次确认、`AntiTaskChecklistDock`（`update_steps` / `update_focus` / ACP `plan` 实时任务进度清单）。
  - `584c99a`：P0 四项原生对齐（上下文窗口进度条 + `/compact` 压缩入口、子代理实时活动状态 + 孙代理层级标记、会话产物预览条 `AntiArtifactBar` + `#L10-L20` 路径修复、宿主 MCP/Rules/Plugins 桥接）。
  - `f460f76` / `aceabf6` / `0e83b04`：P1 语义自动标题（`session_info_update` + `title_manual` 防覆盖）、`ask_question`「跳过提问」+ 主输入框自定义回复（`cancel` → `steer`/直发）、上游 `current_mode_update` 反向同步 UI 与权限守卫、执行策略弹窗内「永久白名单」查看与单条/清空管理。
- **已确认的用户范围偏好（接手时遵守）**：
  - 任务清单进度面板仅在 AgyChat 页提供，不扩到其他聊天页。
  - 子代理暂不做过程抽屉展开（界面暂无合适位置），保持状态与孙代理层级标记即可。
  - 早期清单中的第 8 项已明确**不需要做**。

---

## 2. P0 — 实锤逻辑 Bug、死锁与竞态（强烈建议优先修复）

### P0-1. `create_session` 与 `submit_run` / 队列派发存在 AB-BA 死锁 + 临时 `AntiSessions()` 覆盖回调
- **位置**：
  - 锁顺序 A→B：`server/routes/anti.py:1164-1178, 1346-1352` → `server/services/agy_runtime.py:4119-4129`（`submission()` 跨 `yield` 持有 `runtime._lock`）→ `server/services/anti_engine.py:1866, 2955-2956`（获取 `AntiSessions._local_lock`）。
  - 锁顺序 B→A：`server/services/anti_engine.py:617-624`（`create()` 持有 `_local_lock` 期间调用 `_enrich_session()` → 间接获取 `runtime._lock`）。
  - 临时实例覆盖回调：`server/routes/anti.py:804, 870, 943, 977, 994, 1008, 1024` 直接调用 `AntiSessions()` 而非 `_get_sessions()`，每次 `/profiles`、`/quota`、`/stats` 请求都会重建实例并重写全局 worker 的 6 个回调 lambda。
- **建议修法**：
  1. `create()` 中在释放 `self._local_lock` 之后再调用 `self._enrich_session()`，统一全局锁序为 `runtime._lock` → `_local_lock`（或避免 `submission()` 持大锁跨 IO）。
  2. 将 `server/routes/anti.py` 中所有直接 `AntiSessions()` 全部替换为 `_get_sessions()`。

### P0-2. `anti:runtime` 事件同步存在三连 Bug（审批态清零、请求风暴、子代理字段错配）
- **位置**：
  - `webui/src/hooks/useSessionUnreadEffects.ts:141-204`
  - `server/services/anti_engine.py:1091-1126, 1565-1578, 1765-1798, 1808-1822`
  - `server/services/agy_runtime.py:147-177, 3872-3889`
- **现象与根因**：
  1. **等待审批清空 `active_run_id`**：`anti_engine.py:1121` 推 `status: "waiting_input", run_id: rid`，前端 `useSessionUnreadEffects.ts:175` 写死 `active_run_id: payload.status === 'running' ? payload.run_id : null`，审批一弹出侧栏就掉回空闲态，且随后 `_handle_worker_approval_changed` 又推 `status: "running"` 形成来回抖动。
  2. **流式阶段高频失效风暴**：每条 `steps.update` / `context.update` / `session.title` / `session.mode` 都会推 `status: "running"`，前端 L192 每次都 `invalidateQueries(['anti-runs', sid])` 和 `['anti-queue', sid]`；而 `status === 'idle'` 结束时反而不刷新 `anti-runs`/`anti-sessions`（导致新生成的 `artifacts`、`grants` 等要等 5s 轮询）。
  3. **子代理字段错配与残留**：`_handle_worker_watch_state_changed` 读取了不存在的 `subagent_active_count`/`subagent_blocked_count`（恒为 0），丢失了 `subagent_count` 与 `active_subagents`；任务结束时未显式发送 `subagent_state: "none", active_subagents: [], subagent_count: 0`，导致旧子代理条残留至下次 5s 轮询。
  4. **强制取消复活竞态**：`_force_finalize_cancelled` 发 `status: "idle"` 后，被唤醒的 `_handle_incoming_request` `finally` 块调 `_notify_approval_changed()`，若 `worker.active_turn` 尚未清空会再推一次 `status: "running"` 把已取消任务复活。
  5. **`approval.queue_updated` 未转发**：`agy_runtime.py:1170, 1180-1184` 发往 `on_event` 的 `approval.queue_updated` 在 `anti_engine.py:1061-1089` 被静默丢弃。
  6. **持久化白名单异常挂死 RPC**：`agy_runtime.py:1203` 调 `append_workspace_permission_allow(rule)` 未包 `try/except`，IO 异常会跳过 `self._reply(req_id, ...)` 导致 ACP 永久挂死。
- **建议修法**：
  1. 前端保留 `waiting_input` 的 `active_run_id: (payload.status === 'running' || payload.status === 'waiting_input') ? (payload.run_id ?? row.active_run_id ?? null) : null`。
  2. 区分「状态跃迁（idle→running / running→idle）」与「局部字段增量（title/mode/steps/context）」：局部增量直接 `setQueryData`，不再全量 `invalidateQueries(['anti-runs'])`；`status === 'idle'` 且终态时定向失效 `anti-runs`、`anti-queue`、`antiSessions`。
  3. 后端统一推送 `subagent_state`、`subagent_count`、`active_subagents`，并在终态显式归零；`patrol_background_watchers` 对比完整摘要签名而非只比 `state`；`append_workspace_permission_allow` 加 `try/except`。

### P0-3. 子代理唤醒续跑（`run_continuation_turn`）断链：不可插话、不可软停、重复计费、吞错误
- **位置**：`server/services/agy_runtime.py:2642, 2724-2778, 2939-2976, 3098-3108, 3232-3240`；`server/services/agy_protocol.py:3043-3100, 3253-3316`。
- **现象与根因**：
  1. `run_continuation_turn()` 创建 `_ActiveTurn` 后**从未调用 `turn.prompt_queued.set()`**：`steer_turn()` 恒拒 409（续跑插话循环成死代码）；`cancel_turn(force=False)` 不发送 `session/cancel`（上游子代理停不掉）。
  2. `PromptOutcomeWatcher.export_cursor()` 导出的仍是第 1 轮起始偏移，未在交接点推进；续跑第 2 轮用同一偏移重新扫描，导致第 1 轮 token 和费用在 `runs.usage_json` 和 `AgyLedger` 中**重复计费（N 次续跑计 N 倍）**。
  3. 续跑路径未调 `outcome_watcher.check(...)`，且 L2939 丢弃了 `box`，429/坏线程/插话 RPC 报错都会被静默当成空回答 `success`。
  4. L2776 `on_turn_prepared(...)` 缺少 `effective_model` / `orchestrator_planner` / `orchestrator_executor`。
- **建议修法**：在 `run_continuation_turn()` 启动时置位 `turn.prompt_queued.set()`；交接前推进 `PromptOutcomeWatcher` 游标至当前已消费末尾（仅统计本轮增量）；补齐 `box` 错误检查、`outcome_watcher.check()` 与 `on_turn_prepared` 完整元数据。

### P0-4. 宽泛字符串匹配 `"rate"` 误触发 60 秒账号熔断与队列暂停
- **位置**：`server/services/agy_runtime.py:2543-2553`；`server/services/agy_protocol.py:2538-2547`；`server/services/anti_engine.py:1441, 1580-1583`。
- **现象与根因**：
  1. `if "rate" in lower` 会命中 `"generate"` / `"operate"` / `"separate"` / `"iterate"` / `"moderate"` 等普通报错词（如 `"Failed to generate response"`），误判为 `rate_limited`、拉闸 60s 并暂停排队消息；且该分支未调 `_parse_reset_seconds()`。
  2. `agy_protocol.py:2538` 将所有 `stop_reason == "refusal"`（包含无错误步的安全拒答）一律归为 `QUOTA_EXHAUSTED`。
  3. `anti_engine.py:1441` 的 `"auth" in error.lower()` 会误中 `"author"` / `"authority"`。
- **建议修法**：改用词边界正则匹配（如 `\brate[\s_-]?limit`, `\b429\b`, `\bquota\b`, `\bresource_exhausted\b`），并接入 `_parse_reset_seconds()`；区分安全拒答与配额耗尽；登录错误收窄为明确鉴权短语。

### P0-5. `delete(sid)` 先提交删库再检查 worker 保护，导致进程泄漏
- **位置**：`server/services/anti_engine.py:676-704`；`server/services/agy_runtime.py:4698-4708`。
- **现象与根因**：`delete()` 仅检查 SQLite 活跃 run，直接提交删除 `sessions`/`runs`/`run_events`/`queued_prompts` 后才调 `runtime.close_session(force=False)`。当存在 `background_watching`、待审批或子代理工作时抛 409，但数据库记录已删空，ACP 子进程无法再被管理或回收。
- **建议修法**：删库前先检查 worker 保护状态（或先 `close_session` 成功后再提交删库）。

### P0-6. 损坏线程（`thread_broken=True`）跨账号切换后无限复活死循环
- **位置**：`server/services/anti_engine.py:1454-1459, 1904-1910, 318-352`。
- **现象与根因**：`thread_broken` 只删了当前 `profile_id` 对应的 `profile_conversations`，切过账号的会话在下一轮 `submit()` 发现 `sessions.conversation IS NULL` 后，会从 `profile_conversations` 捞回旧账号里的损坏 `conversation_id` 再次失败。
- **建议修法**：`thread_broken` 时清空该 `session_id` 在 `profile_conversations` 下匹配该坏 `conversation_id`（或全部）映射行。

### P0-7. 交互提问 `ask_question` 子代理识别失败 + `reject` 误选最后一项
- **位置**：`server/services/agy_approvals.py:126-145`；`server/services/agy_protocol.py:196-221`；`server/services/agy_runtime.py:1193-1213`。
- **现象与根因**：
  1. `is_user_input_request` 只判断 `tid.startswith("interaction_")`，子代理转发的 `<child_id>:interaction_xxx` 会被错判为普通审批并丢失选项。
  2. `extract_permission_prompt` 把 `default_option` 设为 `q_options[-1]["id"]`，导致对提问发 `decision="reject"` 且无 `option_id` 时会误发送最后一个选项而非 `cancelled`。
  3. 仅读取 `tool_call["title"]` 和 `opt["name"]`，未读取 `rawInput.question`/`prompt` 和 `opt.description`。
- **建议修法**：先剥离子代理 `<child_id>:` 前缀再判 `interaction_`；`prompt_type == "question"` 且未选 `option_id` 时一律回 `cancelled`；补读 `rawInput` 问题文案与选项说明。

### P0-8. 前端核心状态同步与竞态 Bug（6 处）
1. **`liveContext` 在 `/compact` 或重置 ACP 后不复位**（`webui/src/pages/AntiChat.tsx:1074-1088`）：只监听 `[sid]` 未随 `activeRunId` / compact / reset 清理，导致压缩后仍卡死在旧的 90% 红条。
2. **SSE 转终态闪空 & `startedLive` 泄漏**（`webui/src/pages/AntiTaskProgress.tsx:371, 394-466`）：`active: true -> false` 时立即 `setStreamEvents([])` 且切换 queryKey，步骤条会闪成「此轮没有步骤记录」；SSE 瞬断直接 `source.close()` 无重连且触发 7 个查询失效；`startedLive` 永不复位导致旧轮次刷新误重置当前轮的 `lastActivityAt` 并抢滚动。
3. **`EXECUTION_POLICIES` 回退 ID 拼写错误**（`webui/src/pages/AntiChat.tsx:230-236, 829-833`）：查找 `'accept-edits:auto'`（实际为 `'accept-edits:auto-accept-edits'`），命中回退会悄悄降级成 `Edit · 逐次审批`。
4. **模型未加载完就提交静默改用默认模型**（`webui/src/pages/AntiChat.tsx:891-926, 1476-1493`；`AntiModelSelector.tsx:163-171`）：`models` 加载中/失败时 `allUpstreamItems` 回退为 `[DEFAULT_MODEL]`，把已保存的其他模型/编排预设强行改写成 `gemini-4-hydrogen-high`；另 `plain`+`efforts` 模型在提交与持久化之间存在 ID 拼接不一致。
5. **`usePageState` 切回会话覆盖服务端最新偏好 & 破坏 memo**（`webui/src/pages/AntiChat.tsx:528-533, 806-821, 944-974`；`utils/pageState.ts:51-65`）：重访会话时 `usePageState` 优先本地缓存且 `prevServerModeRef` 以当前 `session.mode` 初始化，导致切去别的会话期间服务端变化的 `mode`/`model`/`effort` 无法回写本地；`usePageState` 每次渲染返回新函数引用，破坏下游 `useCallback`/`useEffect`。
6. **审批队列交互细节竞态**（`webui/src/pages/AntiChat.tsx:1183-1195, 1316-1337, 1662-1726, 2082-2105`）：
   - 运行中批复后未乐观剔除 `session.pending_approvals` 中的 `approval_id`，短时间连点触发 409；
   - `approvalQueueIndex` 在队列清空后未归 0；点击内联提示「查看下方操作栏」只 focus dock 未切到对应 `approval.id`；
   - `replyToQuestionFromComposer` 吞 409 后仍按运行中 `steer`，且成功时弹出误导文案「已向当前任务发送插话纠偏」。

---

## 3. P1 — 协议解析、持久化与前端交互遗漏

### P1-1. 思考块（Thinking）在调用工具时不关闭
- **位置**：`server/services/agy_protocol.py:1511-1534, 1690-1700`
- **问题**：`tool_call` 到来时未关闭 `self._thought_idx`，整轮多段思考全部并入 Step 0 且持续显示「进行中」，破坏时间线顺序。

### P1-2. `AntiStep` 剥离 `image_path` / `diff_omitted`，且多项协议事件/工具详情未解析
- **位置**：`server/routes/anti.py:505-520, 1188-1190`；`server/services/agy_protocol.py:45-60, 254-408, 741-759, 1731-1817`。
- **问题**：
  1. `GET /events` 经 `AntiStep` 校验剥掉了 `image_path` 和 `diff_omitted`（实时 SSE 有、刷新后消失）。
  2. `PROMPT_ACTIVITY_UPDATES` 中的 `compaction_update` / `compaction_summary_chunk` / `plan_update` / `plan_removed` / `agent_message` / `agent_thought` 在 `normalize()` 中无处理（`/compact` 过程几乎空白）。
  3. `build_edit_patch` 只认 `ReplacementChunks`/`TargetContent`/`ReplacementContent`，不认 `edit_file` 的 `old_string`/`new_string`/`old_text`/`new_text`/`edits` 与 `write_file` 的 `content`/`CodeContent`；相对路径按服务器 CWD 而非 `workspace` 读取导致行号错位；任意无关字段截断就整块丢弃 diff。
  4. `step.detail` 未兜底 `rawInput` 的 `AbsolutePath`/`file_path`/`DirectoryPath`/`Query`/`Role`/`Description`/`Task`；`output_text` 未读取标准 ACP `content` 文本块及 `rawOutput.stdout`/`stderr`；`ReadRepair` 在 Windows 上未做大小写/路径归一化。

### P1-3. 任务清单 `steps.update` 检测、清空与持久化缺口
- **位置**：`server/services/agy_protocol.py:958-981, 1668-1685, 1839-1855`；`server/services/anti_engine.py:1526-1536, 1959-1988, 2014-2023`；`webui/src/pages/AntiChat.tsx:2200`；`webui/src/components/AntiTaskChecklistDock.tsx:18-52`。
- **问题**：
  1. 后端 `_extract_checklist_tool_update` 漏匹配 `"running update_steps"` 与后续仅带 `rawInput.steps` 的 `tool_call_update`；不支持 `steps: []` / `focus: ""` 显式清空；`submit()` 清空已完成清单时未在 `ANTI_RUNTIME` 推送 `task_steps: [], task_focus: null`。
  2. 强杀任务时内存缓存的 `task_steps`/`context` 未落库，重启后回退。
  3. 前端 `AntiChat.tsx:2200` 忽略空数组 `liveChecklist.steps`；`AntiTaskChecklistDock` 在 Agent 改写步骤标题时重置 `userToggled` 强行弹开用户已收起的清单；含 `skipped` 步骤时显示矛盾文案「已完成全部 3/4 项任务（75%）」。

### P1-4. SSE 持久层与流式边缘问题
- **位置**：`server/services/anti_engine.py:103-112, 1046-1050, 2342-2348, 2380-2385`。
- **问题**：
  1. SQLite 瞬态锁错时 `pending_rows.clear()` 永久丢弃最多 64 条事件。
  2. 孤儿 `running` 任务在 `poll_stream_step` 调 `self.run` 而非 `self.refresh`，SSE 永久每 0.6s 空转不结束。
  3. `_RunEventBus.wait` 未为普通事件维护序列号，事件落在两轮之间时固定卡等 600ms。
  4. `events()` 读 `_live_events` 时绕过了 `sid` 归属校验。

### P1-5. `mode` / `permission_mode` 路由默认值与反向切换不对称
- **位置**：`server/routes/anti.py:421, 436, 480`；`server/services/anti_engine.py:662-674, 1727-1754`；`server/services/agy_runtime.py:1030-1033`。
- **问题**：
  1. `AntiRunCreate` / `AntiSessionCompactReq` / `AntiQueueEnqueueReq` 的 `mode` 默认 `"accept-edits"` 而非 `None`，空 body 调 `/compact` 会把 `plan` 会话强行切回 `accept-edits`。
  2. 上游从 `plan` 切回 `accept-edits` 时，`turn.permission_mode` 仍卡在 `"approval-required"`，每次改文件都要审批；反向切入 `plan` 时若已有 `--dangerously-skip-permissions` worker 未同步策略。

### P1-6. 前端高频细节 Bug（7 处）
1. **`AntiArtifactBar` 弹窗无 `Escape`/焦点陷阱 + 切换竞态**（`webui/src/components/AntiArtifactBar.tsx:24-37, 73-123`）：缺 `AbortController`/序号守卫（快切 A→B 会被慢返回的 A 覆盖内容）；未使用 `<ModalOverlay>`/`useOverlayRegistration`，按 `Esc` 关不掉且键盘焦点泄漏到底层。
2. **并行工具导致健康等待被误判卡死**（`webui/src/pages/AntiTaskProgress.tsx:222-233`）：`deriveLiveWaitState` 倒序遇到活跃的 `view_file`/`grep_search` 就立刻返回 `null`，漏掉同时在跑的 `run_command`/`invoke_subagent`，把卡死阈值从 240s 误降为 90s。
3. **确定性 4xx/500 提交报错被隐藏并锁死输入框**（`AntiChat.tsx:1053-1059, 2254-2282`）：仅 `{409,422,429,503}` 清除 `pending`，遇到 400/401/403/500 只显示「无法确认请求是否已送达」且不展示真实错误。
4. **误毁用户未发草稿**：`AntiSubagentStrip` 点「引导处理」（`AntiChat.tsx:2210-2217`）直接覆盖输入框；`switchAndRetry` 重试历史 429 轮（`AntiChat.tsx:1398-1435`）无条件清草稿、丢失引用文件，且切号成功但重发失败时不刷新模型/命令缓存。
5. **斜杠命令菜单限制与边界**：运行中写排队消息时禁用了 `/` 自动补全；打开菜单双发 `/commands`；异步结果变短后 `slashActiveIndex` 越界导致回车无反应。
6. **删除会话泄漏缓存 + 压缩上下文可能插入重复 key**：`remove.onSuccess` 读陈旧 `sid` 且漏清 `anti-queue`/`anti-live`/`draftStore`；`compactContext.onSuccess` 未按 `run.id` 去重且未 `followTail()`。
7. **杂项小缺口**：`AntiSubagentStrip` 树构建缺环检测且 `expanded` 在阻塞解除后不收起；`queuePaused` 在两轮自动派发间隙误闪橙色告警；`'canceled'`/`'cancelled'` 拼写判断不统一；底部新增 Dock 展开时未调 `pinScrollToBottom()`。

---

## 4. P2 — UI 结构、性能与可维护性问题

1. **底部 Dock 叠罗汉严重挤压聊天视口 + 宽度不对齐**
   - `AntiApprovalDock`（`42vh`）+ `AntiQueuedDock`（`max-h-44`）+ `AntiArtifactBar` + `AntiTaskChecklistDock`（`max-h-52`）+ `AntiSubagentStrip` + 停止确认条 + 通知条 + 上下文/授权条 + 输入框，极端同时出现可占 **600–700px**。
   - 宽度不统一：`AntiApprovalDock`/`AntiQueuedDock` 用通栏 `mx-3`，其余四条用居中 `max-w-4xl`。
   - 状态播报重复：审批在气泡内和底部双展示；子代理在 `AntiLiveWaitBanner`、`AntiSubagentStrip`、`AntiQueuedDock` 三处重复出现。
2. **`AntiChat.tsx` 2,700+ 行巨石组件重渲染损耗**
   - `prompt`（每次按键）、`lastActivityAt`（每秒）、`silentNow`（每 5 秒）都在 `Conversation` 顶层触发，导致全部历史轮次与 `AntiTaskProgress` 整页重渲染；`buildSelectorFamilies` 等派生未 `useMemo`。
3. **交互小摩擦**
   - `AntiModelSelector` 选模型或思考档位后立即关弹窗，同时改两项要点两次；Orchestrator 预设的 `subtitle`（如 `Neon High → Hydrogen High`）算出来却未渲染。
   - `AntiQueuedDock` 后端支持 `up`/`down`/`top`，UI 仅暴露「上移」。
   - `AntiChat` 策略弹窗非 Portal `absolute right-0 w-80`，窄屏可能裁切，且在 `role="listbox"` 内嵌了白名单删除按钮。
   - `AntiTaskChecklistDock` 标题栏存在两个相邻按钮干同一件事（多余焦点停靠）。
4. **其他后端运维边角**
   - `reset_runtime(force=True)` 强重连后不推 `ANTI_RUNTIME`，`_handle_worker_async_disconnect` 不清 `queue_pause_reason`。
   - `submit()` 与 `agy-async-wakeup` 竞争可能清空 `_watch_buffer`；晚到 `steer()` 泄漏 `_extra_staging_dirs`。
   - 历史/切号会话的 `brain/{conv_id}` 产物未在 `rescue_conversation_files()` 中独立补救；`ANTI_RUNTIME` 未推 `artifacts`。
   - Windows 上 `.ts` 被 `mimetypes.guess_type` 判成 `video/mp2t`、`.webp`/`.m4a` 缺扩展名兜底；`agy_subagent_tracker.py` 未扫描 1 层子代理日志以识别其 kill 掉的 2 层孙代理。

---

## 5. P3 — 与原生 Antigravity IDE 体验的剩余差距

1. **过程卡片未渲染代码 Diff 与 `cwd`**：后端已在 `step.diff` 采集修改补丁，但 `AntiTaskProgress.tsx:511-598` 完全未渲染；`AntiApprovalDock.tsx` 也未渲染 `approval.command` 且无键盘审批快捷键。
2. **实时终端输出默认双层折叠**：过程区和每步命令输出默认全收起，看正在执行的终端输出需要点两次。
3. **缺少单轮重试 / 编辑重发 / 复制残缺输出**：非 429 失败（`cli_error`/`timeout`/`cancelled`/`rejected`）无一键重试，中途停止的半截回复未显示复制按钮。
4. **缺少输入框 `@` 文件路径补全**：目前仅有 `/` 命令补全和手动选附件。
5. **运行中无法预选下一条排队消息的模型或模式**：顶部模型选择器和底部策略按钮在运行中完全禁用。
6. **产物预览缺辅助操作**：缺一键复制 Markdown、弹窗内刷新按钮及 `Esc` 关闭。

---

## 6. 建议分批实施路线

| 批次 | 目标 | 建议纳入项 | 关键验证点 |
| :--- | :--- | :--- | :--- |
| **Batch 1：止血（P0）** | 消除死锁、状态抖动、错误计费与误熔断 | P0-1 ~ P0-8 | 并发建会话+提交压测；续跑 `steer`/`cancel`/单次计费测试；`anti:runtime` 审批态/终态/子代理单测；`AntiTaskProgress` 终态无闪空测试 |
| **Batch 2：打磨（P1）** | 补齐协议展示、防竞态与防毁草稿 | P1-1 ~ P1-6 | 思考块多段分段测试；`AntiStep` 保留 `image_path`/`diff_omitted` + OpenAPI 重生；`edit_file`/`write_file` Diff 单测；`AntiArtifactBar` Esc 与乱序响应单测 |
| **Batch 3：质感（P2/P3）** | 收敛底部 Dock 布局、减重渲染、补齐原生高频体验 | 统一 Dock 宽度与互斥折叠、渲染 inline Diff & `approval.command`、单轮重试/残缺复制、模型+档位连选、按需 `@` 文件提及 | 窄屏/多 Dock 同时激活视口检查；`AntiChat.tsx` 拆出独立 `TurnItem` memo 降重渲染 |

---

## 7. 交接纪律与验证命令

- **仓库卫生（`AGENTS.md` / `tests/test_repo_hygiene.py`）**：
  - 严禁在仓库根目录新增散件；临时文件放 `temp/`，归档文档放 `docs/archive/kebab-case-YYYYMMDD.md`。
  - 严禁 `git add -A`，始终显式指定文件路径提交。
- **契约同步**：改动 `server/routes/anti.py` Pydantic 模型后，必须同步重新生成 OpenAPI 与前端类型：
  ```powershell
  $env:GA_ROOT="d:\study\GA"; python scripts/export_openapi.py; npm --prefix webui run api:generate
  ```
- **回归验证命令**：
  ```powershell
  # 后端核心测试（Windows 注意加 --basetemp 避免 260 字符路径超限）
  $env:GA_ROOT="d:\study\GA"; python -m pytest tests/test_anti.py tests/test_anti_acp.py tests/test_api_contract.py tests/test_repo_hygiene.py --basetemp=temp/pytest_handover -q

  # 前端类型检查与测试
  npm --prefix webui run lint
  npm --prefix webui test -- --run
  ```
- **已知无关存量失败**：`tests/test_font_service.py::test_latin_only_download_verifies_sha256_and_installs`（因 `font_service.py` 走 `direct_requests_session` 而单测 mock 了 `requests.get`），与 AgyChat 无关，勿误改。
- **桌面构建红线**：若涉及打包，必须仅走 `build_all.bat` / `python scripts\build_all.py`，禁止手拼 `tauri build` 或 `npm run desktop:build`。
