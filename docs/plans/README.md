# 计划文档索引（docs/plans）

- 最后整理：2026-09-23
- 口径：**以代码、提交与构建产物为准**，不采信计划文档的自述状态。历史上已抓到 5 处自述与事实不符（清单见 §3）。
- **关系治理唯一方案**：[`gahub-frontend-implementation-plan.md`](./gahub-frontend-implementation-plan.md)。
- **待办唯一入口**：[`TODO_REMAINING.md`](./TODO_REMAINING.md)。其他文档只保留规格、证据或历史记录，进度一律回到那里更新。

---

## 1. 状态图例

| 标记 | 含义 | 该怎么处理 |
|---|---|---|
| ✅ 已完成 | 动作全部落地，且有提交/产物证据 | 保留为设计记录；可收进 `docs/archive/` |
| 🟡 部分完成 | 部分落地，仍有明确剩余动作 | 剩余部分已汇总进 `TODO_REMAINING.md` |
| ⏹ 已过期 | 描述的状态已被后续实现推翻 | 应收进 `docs/archive/` |
| ⛔ 已作废 | 旧决策已被新权威方案取代 | 只保留跳转页，禁止继续执行 |
| 📌 活文档 | 持续维护的清单 / 规格 / 参考 | 就地更新，不归档 |

## 2. 一览

### 2.1 docs/plans/

| 文档 | 状态 | 结论与证据 |
|---|---|---|
| `restore-session-scoped-fix-plan.md` | ✅ 已完成 → 已归档 | 步骤 1–5 全部落地并提交 `46ffcb4`（09-15）。`conversations.py:342/:369` 使用 `session_id` + `archive_override`；`session_runtime_factory.py:170` 支持 override |
| `restore-session-scoped-fix-checkpoint-2026-09-15.md` | ⏹ 已过期 → 已归档 | 文中「route 仍调进程级 `AgentService.instance()`」已不成立 |
| `restore-ui-interaction-spec.md` | 🟡 部分完成 | adopt / 来源徽标 / 入口 / 后端契约已落地（`a7c3cab`、`f2061ff`、`64df128`）；§1.1、§2.2、§2.3、§2.4 因「restore 动作整体下线」而作废；剩 §6.3 一个决策 |
| `feishu-import-task-brief.md` | ✅ 主体完成 → 已归档（`docs/archive/feishu-import-task-brief-20261215.md`） | 飞书集成与 `IMRegistry` 已下线移除，保留历史记录 |
| `conductor-task-model.md` | ⏹ 已下线 → 已归档（`docs/archive/conductor-task-model-20261215.md`） | Conductor 已从主干移除（`431782f`），完整代码快照保留在 tag `archive/pre-remove-conductor-goalhive` |
| `child-process-lifecycle.md` | 🟡 代码已实施并进包 | 实现已提交（`f6f5732`、`20ad092`）；**2026-09-18 重建后新包已含 `20ad092`**（见 §4.1）；**§8.5 实机验收仍未做** |
| `ga-supervisor-protocol-patch.md` | ✅ 已完成 → 已归档 | 补丁包已执行完毕：GA `04f0d9d`（2026-09-18 06:25） |
| `ga-side-handover-g1g2.md` | ✅ 已完成 → 已归档 | 交接单已被接收方执行（GA `04f0d9d`）；文中「GA HEAD `aba30f7`」已过期 |
| `PLAN_REMAINING_AUDIT_20260918.md` | 📌 历史分析记录 | 保留盘点过程与证据；其中旧边界批次已被 2026-09-20 方案取代，不再执行 |
| `gahub-frontend-implementation-plan.md` | 📌 权威方案 | **GA/GA-Hub 关系治理唯一架构与实施依据**：特殊 frontend + 双连接面 + Memory 授权编辑 |
| `next-phase-roadmap-20261123.md` | 📌 活文档 | **2026-11-23 四方向演进细化方案**（基线 `e4fd708` / 上次包 `0874252`）：桌面图标收尾与重建、`Autonomous`/`AntiChat`/`Conductor` UI 收口、Agy 隔离与 Nova ACP 协议对齐、DB/内存技术债实况 |
| `resource-optimization-plan-20261127.md` | ✅ 代码全部落地 | **2026-11-27 全栈资源占用优化与绿色更新体系重构方案**（基线 `62fcf82`）：四波次代码全部完成并通过 `pytest`（1556 passed）、`vitest`（1220 passed）、`tsc`/`api:check`/`vite build` 与 Rust `cargo test`（40 passed），待退出当前运行的 GA-Hub 后执行 `build_all.bat` 重建新便携包 |
| `architecture-governance-plan-20261216.md` | 📌 活文档 | **2026-12-16 v1.5.0 架构治理与运行期隔离实施方案**（基线 `7bdd9ce`）：Wave 5（异步 `Depends` 与 Agy 慢任务执行器三车道隔离）→ Wave 6（L0–L3 测试分级、`AntiSessions` 状态收权、嵌套机器错误码）→ Wave 7（前端状态下沉与后端门面解耦）→ Wave 8（SQLite 事务统一与按需演进） |
| `TODO_REMAINING.md` | 📌 活文档 | **唯一待办入口**（波次顺序 + 决策区 + 已收口清单）。原 W0（key 轮换）/ W1（重建与验收）已于 2026-09-18 按用户决定移出，故波次从 W2 起 |

### 2.2 docs/architecture/

| 文档 | 状态 | 结论 |
|---|---|---|
| `GA_HUB_BOUNDARY_PLAN.md` | ⛔ 已作废 | 旧“只允许 HTTP/SSE、Hub 不 import GA”方案不再采用；文件已改为跳转页 |
| `GA_HUB_DEPENDENCY_PLAN.md` | ⛔ 已作废 | 有效分析已合并到权威实施方案；文件已改为跳转页 |
| `conductor-reliability-plan.md` | ⏹ 已下线 → 已归档（`docs/archive/conductor-reliability-plan-20261215.md`） | Conductor 已从主干移除（`431782f`），完整代码快照保留在 tag `archive/pre-remove-conductor-goalhive` |
| `api-contract-generation.md`、`llm-preference-store.md`、`session-runtime-controls.md` | 📌 架构参考 | 非计划文档，随实现更新 |

### 2.3 docs/ 根与其他

| 文档 | 状态 | 结论 |
|---|---|---|
| `docs/BACKLOG.md` | 📌 活文档 | 历史多轮扫描的条目绝大多数已勾销（`[x]`）；剩余 `[ ]` 已汇总进 `TODO_REMAINING.md` |
| `docs/BUILD.md`、`docs/archive/conductor-subagent-model-policy-20261215.md` | 📌 参考手册（后者已随 Conductor 下线归档） | 非计划文档 |
| `temp/restore-session-scoped-implementation-checkpoint.md` | ⏹ 已过期 | 本地草稿（未跟踪），内容同 2.1 的 checkpoint |

---

## 3. 已知的「文档自述失真」（复发点）

计划文档的自述状态**不可信**，本轮已逐条纠正。**新增计划时请遵守**：状态行必须带提交哈希或产物时间戳，否则下次盘点仍会误判。

| 文档 | 原自述 | 事实 |
|---|---|---|
| `restore-session-scoped-fix-plan.md` | 「尚未开始步骤 2」 | 5 步全部完成并提交（`46ffcb4`） |
| `conductor-task-model.md` | 「GA 侧 G1–G4 未开工」 | G1+G2 已于 2026-09-18 完成（GA `04f0d9d`） |
| `child-process-lifecycle.md` §8.5 | 读起来像「未实施」 | 代码已实施，缺的只是实机验收 |
| `docs/BACKLOG.md` 2026-09-05「引擎无 journal」 | `[ ]` | 引擎侧已实现写盘（`conductor_journal.py` + `gahub_app.py:238`） |
| `PLAN_REMAINING_AUDIT_20260918.md` §1 #1 | 「桌面端未重建，`target` 下无 exe」 | **错**：exe 存在，只是构建落后于 3 个提交（见 §4） |

## 4. 构建产物事实

### 4.1 当前包（2026-09-18 14:43 / 14:54 重建）

- `src-tauri/target/x86_64-pc-windows-msvc/release/`：
  - `ga-hub-sidecar.exe` —— 2026-09-18 **14:43:01**，46,470 KB
  - `ga-hub-desktop.exe` —— 2026-09-18 **14:54:23**，6,224 KB
- 打包内前端 `_up_/webui/dist/index.html` 与工作区 `webui/dist/index.html` **逐字节一致**（sha256 前缀同为 `6c90ea24b5ed7bf7`）；工作区 `dist/assets` 的 95 个文件**全部在包内**（含本次会话栏 chunk `LiveChat-Cr41SXJI.js`）。
- 因此 09-16 的 `20ad092`、`348345e`、`ca0c278` 与 09-18 的会话栏改动**都已在包里**。
- 构建方式：`python scripts/build_all.py`（前端 9.6s + sidecar 64.8s + Tauri 72.4s = 147s），产物守卫通过。

### 4.2 历史：为什么当时判定「需要重建」（2026-09-18 早间实测）

- 当时 `ga-hub-sidecar.exe` 停在 09-16 **10:50:59**、`ga-hub-desktop.exe` 停在 10:52:09，
  打包内 `index.html` sha 前缀 `114be840d2ab74dd` —— 09-16 10:52 之后的提交都不在包里：

| 提交 | 时间 | 改了什么 |
|---|---|---|
| `20ad092` | 09-16 13:43 | `child_job.py` + `conductor_client.py`（cmd.exe 中介启动 —— 修「冻结侧车 spawn 挂死」） |
| `348345e` | 09-16 14:05 | `webui/src/pages/Conductor.tsx`（启动窗口 UX 收口） |
| `ca0c278` | 09-17 20:59 | `server/services/mykey_service.py`（默认端点切 KV） |

- 当时的结论是「需要重建」，理由不是「从未构建」，而是「构建落后于 3 个提交」—— 已于 §4.1 完成。
- 参照：GA 侧引擎改动（如 `04f0d9d`）**不需要重建** —— 引擎是以 `python.exe` 直接运行的脚本（`D:\study\GA\frontends\gahub\gahub_app.py`），重启引擎即生效。

---

## 5. 归档（2026-09-23 已执行）

以下 4 份已完成 / 已过期文档已移入 `docs/archive/`：

- `docs/archive/restore-session-scoped-fix-plan.md`（已完成）
- `docs/archive/restore-session-scoped-fix-checkpoint-2026-09-15.md`（已过期）
- `docs/archive/ga-supervisor-protocol-patch.md`（已完成）
- `docs/archive/ga-side-handover-g1g2.md`（已完成）

引用修正：`ga-side-handover-g1g2.md` 内两处指向 patch 包的引用已改为 `../archive/`、`docs/archive/` 形式；原列出的 `restore-ui-interaction-spec.md:6` 引用经核已不存在，无需处理。
