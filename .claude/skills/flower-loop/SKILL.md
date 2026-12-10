---
name: flower-loop
description: "启动或运行 Flower Loop v2（单主控 + 弹性多具名子 Agent 协同闭环）：只需打开单个 agent-flower 主控窗口，即可按问题量与复杂度弹性并行拉起 1～N 个具名子 Agent（agent-cc / agent-cc-find / agent-agy / agent-agy-find），简单问题 2 层直出秒修，大批量/复杂问题横向扇出或按需调 trellis/Codex 冲刺，主控统一二审、精确提交、CI 发版、US 在线升级与 24 小时周期监控回归。调用方式：/flower-loop [flower|patrol|bootstrap]（亦兼容旧五窗角色参数）。"
---

# flower-loop（花环弹性协同闭环 v2）

用于在 `vibecoding-bench`（`flower2api` 分支）快速拉起并持续运转 **单主控 + 弹性具名子 Agent** 多角色协同排障、修复、发版、线上升级与 24 小时监控闭环。

v2 架构的核心设计原则：**单入口防失联、弹性调度不死板、硬底线不放松**：
- **只开 1 个主控窗口（`agent-flower`）**：消除跨窗口 IPC 丢失、安全分类器超时与独立窗口卡死失联；
- **4 个角色蓝图支持多实例横向扇出（`.claude/agents/agent-*.md`）**：不是死守“1 CC + 1 AGY”，而是按问题数量与零交集文件锁自由扇出（问题少拉 1–2 个；一次扫出 5–8 个 Bug 时可同域横向开 2–3 个 `agent-cc`/`agent-agy` + 多个 `agent-*-find` 分片并行）；
- **执行层弹性（2 层直出为主，Codex 按需冲刺）**：根因清晰的小～中修复直接由子 Agent 2 层改码跑测（零中转、最快）；跨多模块大重构或批量冲刺时，子 Agent 可按需调 `trellis channel` 派 Codex（守全局 `≤ 6`、单域 `≤ 3` 配额）；
- **生命周期弹性**：新批次拉全新干净子 Agent 防上下文膨胀与 `/compact` 打转；同批运行中补充线索或顺手加单时，直接 `SendMessage` 热续接；
- **工具层硬隔离 + 零 Git 锁冲突**：`agent-cc-find` / `agent-agy-find` 在工具白名单层禁用 `Write`/`Edit` 物理零写入；全部修复子 Agent 严禁 `git commit`，由主控 `agent-flower` 二审后按精确路径统一提交。

---

## 一、快速启动（单主控模式，默认模型 `gemini-4-neon[1m]`）

```bash
# 1. 在当前终端直接启动单主控窗口 agent-flower（最简推荐）
python3 .claude/skills/flower-loop/scripts/launch_flower_loop.py --mode single --model 'gemini-4-neon[1m]'

# 2. Windows Terminal 新标签页拉起单主控窗口
python3 .claude/skills/flower-loop/scripts/launch_flower_loop.py --mode wt --model 'gemini-4-neon[1m]'

# 3. tmux 后台会话拉起单主控窗口
python3 .claude/skills/flower-loop/scripts/launch_flower_loop.py --mode tmux --model 'gemini-4-neon[1m]'

# 4. 仅打印可直接复制的启动命令（默认模式）
python3 .claude/skills/flower-loop/scripts/launch_flower_loop.py --mode print --model 'gemini-4-neon[1m]'

# 5. 如确需退回旧版 5 个独立窗口，可附加 --legacy-5pane（支持 --cc-model 等逐角色覆写）
python3 .claude/skills/flower-loop/scripts/launch_flower_loop.py --legacy-5pane --mode wt --model 'gemini-4-neon[1m]'
```

若已在现有 Claude Code 会话中，只需 `/rename agent-flower` 后输入 `/flower-loop` 即可进入闭环。完整速查见 `references/bootstrap-prompts.md`。

---

## 二、角色蓝图与弹性调度策略（`.claude/agents/agent-*.md`）

| 角色蓝图 / `subagent_type` | 并发实例 | 工具权限与定位 | 明确禁止 |
| --- | --- | --- | --- |
| `agent-flower`（主控） | 唯一交互主会话 | 总协调与终审：紧急 P0 可先 1–2 分钟快定位再派修，大范围排查外包给 `*-find`；按问题量自由横向扇出子 Agent 并仲裁独占文件锁与 `trellis` 配额；**二道审查全部生产 diff 并统一按精确路径本地提交**；维护透明三段式汇报；统筹推仓发版、`us` 在线升级与 `CronCreate` 24 小时周期监控 | 不越过双审与测试直接提交；不在未清锁时重叠派发共享文件；未经授权不擅自发版 |
| `agent-cc-find` | `1..N` 并行分片 | **CC V1/V2 与公共后台只读巡检**（`tools: Read, Glob, Grep, Bash`）：可按子主题分片并行（如请求错误、节点/容器日志、CC 缓存审计），输出透明三段式报告 | **物理+纪律双重 0 写入**、不做 git/线上变更、不占 `trellis channel`/Codex、不越界深挖 AGY |
| `agent-agy-find` | `1..N` 并行分片 | **AGY 专属只读巡检**（`tools: Read, Glob, Grep, Bash`）：可按子主题分片并行（如 409/503 链路、`agy_tool_receipts`、AGY 大上下文缓存归因、AGY 节点健康），输出透明三段式报告 | **物理+纪律双重 0 写入**、不做 git/线上变更、不占 `trellis channel`/Codex、不越界深挖 CC |
| `agent-cc` | `1..N`（按零交集文件锁） | **CC V1/V2 与公共编排修复**（`tools: Read, Write, Edit, Bash, Glob, Grep`）：小～中修直接 2 层落地跑测；大重构/多点冲刺按需调 `trellis channel` 派 Codex（CC 线 ≤ 3/6）；执行一道反过度防御自审与宿主机独立测试 | 不越出主控授权的文件锁；**严禁 `git commit`/`push`/`add -A`/`stash`/`checkout -- .`/`reset`**（由主控统一提交） |
| `agent-agy` | `1..N`（按零交集文件锁） | **AGY V2 修复**（`tools: Read, Write, Edit, Bash, Glob, Grep`）：小～中修直接 2 层落地跑测；大重构/多点冲刺按需调 `trellis channel` 派 Codex（AGY 线 ≤ 3/6）；仅改内核时两次确定性重建 1.5.20 包；执行一道自审与宿主机独立测试 | 不越出主控授权的文件锁；**严禁 `git commit`/`push`/`add -A`/`stash`/`checkout -- .`/`reset`**；避免无故重打内核包清空线上缓存 |

### 弹性调度决策速查

| 场景 | 推荐派发方式 |
| --- | --- |
| **1–2 个紧急 P0（根因明确）** | 主控 1–2 分钟抓准 `file:line` → 直接并行拉 1–2 个 `agent-cc`/`agent-agy`（2 层直出，不套 Codex） |
| **问题集中爆发（4–8 个独立 Bug）** | 主控按**零交集文件锁**横向拆出多个 `agent-cc`/`agent-agy` 并行（如 `images/account/*`、`services/orchestrator/*`、`services/gateway/.../gemini.rs` 各自一队），大单子 Agent 内部可按需再调 Codex（守全局 ≤ 6 配额） |
| **全量巡检 / 多维深挖** | 并行拉 1–N 个 `agent-cc-find` / `agent-agy-find` 按维度或问题域分片只读深挖 |
| **运行中发现关联小缺陷 / 补线索** | 对同一文件锁内的运行中子 Agent 直接 `SendMessage` 增量加单，零冷启动；跨批次新任务则拉全新干净子 Agent |

---

## 三、四条不可妥协的硬底线（越弹性越要守牢）

### 1. 零交集文件锁与 Worker 配额
- 主控每次并行派发写代码子 Agent 时，必须在 prompt 明确写出各自的**独占文件白名单**；同一文件同一时刻仅允许 1 个子 Agent/worker 持有写权限。
- 高频共享文件（`services/orchestrator/cluster_transport.py`、`services/gateway/src/service/request_session.rs`、`.trellis/spec/gateway/backend/service-architecture.md`）实行**显式锁接力**：一方验证并由主控提交后再解锁派给另一方。
- 若启用 `trellis channel` 派 Codex：全局 `max_live_workers = 6`（CC ≤ 3 / AGY ≤ 3）。
- **主控唯一精确提交口**：子 Agent 一律不 `git commit`；主控二审通过后逐项核对 `git diff --cached --stat`，仅对本批验收文件执行精确路径 `git add <files>` 与本地提交，严禁混入其他改动或 `.trellis/tasks/*`。

### 2. 双道「反过度防御 / 极简 Diff」质量门禁（KISS / YAGNI）
- **一道关（子 Agent 交付前自审）**：逐行审阅全部生产代码 `git diff`，坚决清理重复判空/重复校验、无依据 fallback、静默吞错、过宽 `except Exception:`、盲定魔法定时器、脱离根因的顺手重构；新增注释与公共 API docstring 必须为**中文**（含 `@param`/`@return`，复杂逻辑解释“为什么”）。回报必附：`【一审自检：是否打回过过度防御/冗余校验及处理结果】`。
- **二道关（主控 `agent-flower` 提交前终审）**：提交前逐文件核查生产代码 `git diff`，确认零文件越界、零防御膨胀、零未测路径，并核验宿主机测试全绿后提交。

### 3. 防「纯读打转（分析瘫痪）」超时收口
- 主控通过 `ListAgents`、`git diff --stat`、`trellis channel list` 盯盘：
  - 修复子 Agent 超 **10–15 分钟** 无落盘改动且无活跃 `trellis` worker，立即发 `SendMessage` 催促停止扩展阅读、立刻实施最小 diff；
  - 排查子 Agent 超 **10–15 分钟** 仍持续追加查询，立即催促基于现有实锤按三段式收口回报。

### 4. 「判定预期内」透明三段式审计 + 四维全量观测
- 禁止私下静默丢弃“预期内”异常，每轮排查与向用户汇报均按三段式列清：
  1. **【判定预期内 / 正常拦截 / 外部偶发 / 旧版已修】**（频次、样本 ID、依据、**潜在误伤/可优化边界**）；
  2. **【实锤预期外 Bug 清单】**（编号、严重度、频次、样本 ID、精确 `file:line` 根因与修复状态）；
  3. **【待观察 / 运维暗雷】**（低频孤例、高损耗机制优化项、运维隐患）。
- 四维观测（完整 SQL 口径与 SOP 见 `references/monitoring-and-upgrade.md`）：(1) 请求错误与升级/重启窗口 409/503；(2) 后台任务与探针日志；(3) `us`/`main`/`de` 节点与容器日志及 `tcp_mtu_probing=1`；(4) CC/AGY Prompt Cache 缓存丢失识别与透明归因。

---

## 四、发版、`us` 在线升级与 24 小时周期监控 Loop（`agent-flower` 统筹）

1. **发版与 CI 盯盘**：本批实锤 Bug 清零且工作区干净后，按 `deploy/flower2api/SYSTEM-UPDATES.md` 校验 `verify_database_definitions.py`、更新 `platform-release.json`、精确提交并推送 `flower2api`、触发 `gh workflow run v3-release.yml --ref flower2api -f publish=true` 并 `gh run watch` 盯盘。
2. **`us` 在线升级与验活**：CI 绿灯后，按 `references/monitoring-and-upgrade.md` 经 `us` 更新器 Unix Socket 完成 `check → prepare → install` → 核验 `main`/`de` 同步至目标版 `ready` → 核对 AGY 内核摘要 → 核验全部容器 `tcp_mtu_probing = 1`（若重建 `gateway`/`orchestrator` 回退 `0` 立即 `nsenter` 热恢复）→ 立刻拉起 `agent-cc-find` / `agent-agy-find` 做升级后四维回归。
3. **24 小时周期监控闭环**：在 `agent-flower` 中使用 `CronCreate` 注册每 30 分钟错峰巡检（如 `17,47 * * * *`，远小于 `gateway` 2.7h 日志轮转窗口；注意 7 天自动过期及服务重启后需 `CronList` 核查补建）。

---

## 五、按参数执行指令（收到 `/flower-loop [参数]` 时）

- **`/flower-loop`** 或 **`/flower-loop flower`**（默认主控入口）：
  1. 调用 `ListAgents`、`CronList` 并只读核查 `git status -s`、`git log -n 5 --oneline`、`trellis channel list`；如无周期巡检任务，注册 `17,47 * * * *` 监控。
  2. 并行拉起 `Agent(subagent_type="agent-cc-find")` 与 `Agent(subagent_type="agent-agy-find")`（问题多时可按维度继续分片扇出）。
  3. 收到三段式报告后透明汇报用户，并按零交集文件锁弹性拉起 1～N 个 `agent-cc` / `agent-agy` 推进修复 → 主控二审精确提交 → 发版升级 → 回归 Loop。
- **`/flower-loop patrol`**（单次周期巡检唤醒）：按 `references/monitoring-and-upgrade.md` 第三节快扫与响应。
- **`/flower-loop bootstrap`**：运行 `python3 .claude/skills/flower-loop/scripts/launch_flower_loop.py --mode print` 输出启动命令。
- **兼容旧五窗参数（`cc` / `cc-find` / `agy` / `agy-find`）**：若用户用 `--legacy-5pane` 开了独立窗口，直接按对应 `.claude/agents/agent-<role>.md` 角色职责运转，并通过 `SendMessage` 向 `agent-flower` 报到协同。
