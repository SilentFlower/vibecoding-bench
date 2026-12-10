---
name: flower-loop
description: "启动或运行 Flower Loop（花环五窗协同闭环）：由 agent-flower 统筹 agent-cc、agent-cc-find、agent-agy、agent-agy-find 五个独立会话，持续推进「线上巡检发现（含全量预期内审计）→ 隔离并发修复（trellis channel 调度 Codex + 反过度防御双道审查）→ 精确路径本地提交 → CI 签发与线上回归 Loop」。调用方式：/flower-loop <flower|cc|cc-find|agy|agy-find|bootstrap>。"
---

# flower-loop（花环五窗协同闭环）

用于在 `vibecoding-bench`（`flower2api` 分支）快速拉起并持续运转五窗多 Agent 协同排障、修复、发版与回归闭环。

## 一、快速拉起（支持指定模型，启动即自动命名免 `/rename`）

默认模型 `gemini-4-neon[1m]`，可通过 `--model` 统一指定，或按角色单独覆盖（`--flower-model` / `--cc-model` / `--cc-find-model` / `--agy-model` / `--agy-find-model`）。

```bash
# 1. Windows Terminal 一键开齐 5 个带角色标题的标签页（推荐，默认 gemini-4-neon[1m]）
python3 .claude/skills/flower-loop/scripts/launch_flower_loop.py --mode wt --model 'gemini-4-neon[1m]'

# 2. tmux 一键开 5 窗口会话
python3 .claude/skills/flower-loop/scripts/launch_flower_loop.py --mode tmux --model 'gemini-4-neon[1m]'

# 3. 仅打印 5 条现成命令（方便按需挑窗口或换模型）
python3 .claude/skills/flower-loop/scripts/launch_flower_loop.py --mode print --model 'gemini-4-neon[1m]'

# 4. 在当前终端标签单独启动某一角色（可混搭不同模型）
python3 .claude/skills/flower-loop/scripts/launch_flower_loop.py --role flower --model 'gemini-4-neon[1m]'
python3 .claude/skills/flower-loop/scripts/launch_flower_loop.py --role cc --model 'opus[1m]'
```

若已在现有窗口内，先手动 `/rename <角色名>`（`agent-flower` / `agent-cc` / `agent-cc-find` / `agent-agy` / `agent-agy-find`），再输入 `/flower-loop <角色>` 即可进入定位。完整手动启动提示见 `references/bootstrap-prompts.md`。

---

## 二、五窗角色矩阵与严守边界（持续锚定，严禁越界）

| 会话名 | 参数 | 职责与工作方式 | 明确禁止 |
| --- | --- | --- | --- |
| `agent-flower` | `flower` | 总协调：核对五窗分工、持续锚定各窗定位、仲裁共享文件锁与 Worker 配额、二道抽检生产代码 diff、维护汇总汇报（**重点列出全部「判定预期内」项供用户复核**）、防“分析瘫痪”节奏校准、推进推仓发版 CI 盯盘与上线后回归 Loop | 不代替 `*-find` 做宽泛线上扫盘；不代替 `agent-cc`/`agent-agy` 写业务修复代码；未经授权不擅自发版 |
| `agent-cc-find` | `cc-find` | CC V1/V2 与公共后台只读巡检：只读查 US 网关（`gateway.sqlite`、gateway/orchestrator 日志）与 `new-api`，区分预期内外，实锤 Bug（含线上样本与代码根因）移交 `agent-cc` 并抄送 `agent-flower`；发版后做线上回归验收 | **严格 0 写入**（不改代码/配置、不做 git 操作）、不创建/占用 `trellis channel` 或 Codex worker、不碰 AGY 专属排查 |
| `agent-agy-find` | `agy-find` | AGY 专属线上与后台只读巡检：只读查 US/远端节点网关、orchestrator 日志与 `new-api` AGY 渠道，区分预期内外，实锤 Bug 移交 `agent-agy` 并抄送 `agent-flower`；发版后做线上回归验收 | **严格 0 写入**、不占 `trellis channel` 或 worker、不碰 CC 侧排查 |
| `agent-cc` | `cc` | CC V1/V2 与公共编排修复推进：接收 `agent-cc-find` 移交，评估拆批报备 `agent-flower`，通过 `trellis channel` 调度 Codex worker（≤ 3/6），逐行审生产 diff、宿主机全量独立验证、按**精确文件路径**本地提交 | 不越界做宽泛线上巡检、不碰 AGY 专属文件；严禁 `git add -A` / `commit -a` / `stash` / `checkout -- .` / `push` / 擅自发版 |
| `agent-agy` | `agy` | AGY V2 修复推进：接收 `agent-agy-find` 移交，评估拆批报备 `agent-flower`，通过 `trellis channel` 调度 Codex worker（≤ 3/6），涉及内核改动时两次确定性重建 AGY 1.5.20 登记包并同步规格、逐行审 diff、宿主机独立验证、按**精确文件路径**本地提交 | 不越界做宽泛线上巡检、不碰 CC 专属文件；严禁 `git add -A` / `commit -a` / `stash` / `checkout -- .` / `push` / 擅自发版 |

---

## 三、核心协同纪律（所有角色必守）

### 1. 跨窗口通信纪律
- 跨窗口沟通**必须调用 `SendMessage` 工具**（纯文本输出对其他窗口不可见）。
- 收件人统一使用角色名：`agent-flower`、`agent-cc`、`agent-cc-find`、`agent-agy`、`agent-agy-find`；若某窗口刚被手动 `/rename`，`agent-flower` 立即广播最新通讯录。
- `agent-flower` 向忙碌窗口发同步/指令时附带 `notify_when_idle: true`；若遇服务端重启窗口导致投递丢失或断链（例如 `*-find` 以为已移交但修复窗口未收到），`agent-flower` 立即交叉核对并安排补发。

### 2. 共享工作区防撞车与 Worker 配额
- 全局 `max_live_workers = 6`（见 `.trellis/config.yaml`）：CC 线与 AGY 线各自硬上限 **≤ 3/6**。
- **开工报备与共享文件锁**：修复窗口开工前向 `agent-flower` 报备拆批计划、拟改文件清单与 worker 数。
  - 高频共享文件（如 `services/orchestrator/cluster_transport.py`、`services/gateway/src/service/request_session.rs`、`.trellis/spec/gateway/backend/service-architecture.md`）实行**显式文件锁接力**：一方持有修改时，`agent-flower` 通知另一方避让；待持锁方验证并精确提交后，`agent-flower` 立刻下发解锁令。
- **精确路径本地提交**：提交前必须逐项核对 `git diff --cached --stat`，严禁混入其他窗口未提交文件或 `.trellis/tasks/` 未跟踪目录。

### 3. 双道「反过度防御 / 极简 Diff」质量门禁（KISS / YAGNI）
- **一道关（`agent-cc` / `agent-agy` 提交前必审）**：逐行审阅 Codex 产出的生产代码 `git diff`，专门打回清理：
  1. 重复防御（类型系统或上游调用链已保证的不变量严禁二次判空/二次校验）；
  2. 无依据 fallback / 静默吞错 / 过宽 `except Exception:` / 盲定定时器；
  3. 脱离当前 Bug 根因的顺手重构或过度拆函数；
  4. 新增注释必须为中文。
  - 每批收口向 `agent-flower` 汇报时，必附一行：**`【Codex 审查自检：是否打回过过度防御/冗余校验及处理结果】`**。
- **二道关（`agent-flower` 提交后抽检）**：每批本地提交完成后，`agent-flower` 亲自抽检 `git show --stat` 与关键生产代码 diff，确认文件零污染、无防御膨胀。

### 4. 防「压缩后纯读打转（分析瘫痪）」机制
- `agent-flower` 定期对照 `ListAgents`、`trellis channel list` 与改动文件时间戳（`stat`）。
- 若修复窗口在 Codex worker 结束后超过 25–30 分钟零文件改动、无新 channel 且未回复，`agent-flower` 及时发节奏校准指令，推动其停止重复纯读，立刻派 Codex 落地已识别的精修点。

### 5. 「判定预期内」透明审计（固定三段式汇报）
`agent-cc-find` 与 `agent-agy-find` 每轮巡检向 `agent-flower` 汇报时，**禁止私下静默丢弃“预期内”异常**，必须按三段式列清：
1. **【判定为预期内 / 正常拦截 / 外部偶发 / 旧版已修】**：逐类列明错误特征、频次、代表样本、判定依据、以及**潜在误伤/可优化边界**（供用户逐条把关，防止把真实缺陷误判漏修）；
2. **【实锤预期外 Bug 清单】**：编号、频次、样本、代码根因、是否已通过 `SendMessage` 移交对应修复窗口；
3. **【待观察 / 纯运维暗雷】**：低频孤例或运维态隐患。

### 6. 四维全量观测（错误 + 后台任务 + 节点/容器日志 + 缓存丢失识别）
两只 `*-find` 不再只盯请求报错，必须按无重叠边界（CC+公共 vs AGY 专属）每轮覆盖全部 4 个维度（完整判据见 `references/monitoring-and-upgrade.md`）：
1. **请求错误与升级/重启窗口 409 专项审计**（`gateway.sqlite` + `new-api`）；
2. **后台任务与探针日志**（`gateway`/`orchestrator` WARN/ERROR、SSH 隧道、OAuth、额度锁、节点同步状态）；
3. **节点日志与容器日志观测**（`us`/`main`/`de` 上 `flower2api-node-*`、各账号 `-sender`/`-cli`/`network` 日志、重启/OOM、`dockerd` 导入告警及 `tcp_mtu_probing`）；
4. **缓存丢失识别与归因判断**（追踪同会话 `cache_read_tokens` / `cache_write_tokens` / `input_tokens` 与 `[缓存诊断]` 日志，区分正常 TTL/首轮/压缩切号 vs 异常前缀破坏/断点漂移/无故切号/意外冷导入）。

### 7. 发版、US 在线更新与 24 小时持续监控 Loop（`agent-flower` 统筹）
1. **发版与 CI 盯盘**：双线实锤 Bug 清零且工作区干净后，按 `deploy/flower2api/SYSTEM-UPDATES.md` 校验 `verify_database_definitions.py`、更新 `platform-release.json`、提交并推送 `flower2api`、触发 `gh workflow run v3-release.yml --ref flower2api -f publish=true` 并后台 `gh run watch` 全程盯盘。
2. **US 线上升级由 `agent-flower` 统筹落地**：CI 签发绿灯后，按 `references/monitoring-and-upgrade.md` 经 `us` 官方更新器接口完成检查 → 准备 → 安装 → 核验 `main`/`de` 远端节点全部同步至目标版 → 核对 AGY 账号切换新内核摘要 → 校验全部新容器 `tcp_mtu_probing = 1`。
3. **24 小时周期监控闭环**：在 `agent-flower` 中使用 `CronCreate` 注册每 30 分钟错峰巡检（如 `17,47 * * * *`，覆盖 `gateway` 2.7h 日志轮转窗口零盲区；注意会话内任务 **7 天自动过期** 需提醒续期），每次唤醒自动核查四维指标、驱动双 `*-find` 深挖并闭环派修发版。

---

## 四、按角色参数执行指令（收到 `/flower-loop <角色>` 时）

- **`/flower-loop flower`**（或无参数且本窗口名为 `agent-flower`）：
  1. 调用 `ListAgents` 核对 4 个对等窗口在线与名称状态，向它们广播通讯录并锚定各自定位。
  2. 只读核查 `git status -s`、`git log -n 5 --oneline`、`trellis channel list` 掌握工作区基线。
  3. 统筹两只 `*-find` 启动请求链路 + B.1 后台只读巡检，建立持续更新的汇总汇报文档（重点列出所有「判定预期内」项交由用户把关），全程把关文件锁、Worker 配额、双道反过度防御审查与发版 Loop。
- **`/flower-loop cc-find`**：确认本窗口为 `agent-cc-find`（严守 0 写入、不占 worker、不碰 AGY），立即用 `SendMessage` 向 `agent-flower` 报到，开始只读巡检 US 网关 + `new-api` CC V1/V2 异常与 CC/公共后台日志，按固定三段式输出（实锤 Bug 同步移交 `agent-cc`）。
- **`/flower-loop agy-find`**：确认本窗口为 `agent-agy-find`（严守 0 写入、不占 worker、不碰 CC），立即用 `SendMessage` 向 `agent-flower` 报到，开始只读巡检 US/远端节点 + `new-api` AGY 异常与 AGY 专属后台日志，按固定三段式输出（实锤 Bug 同步移交 `agent-agy`）。
- **`/flower-loop cc`**：确认本窗口为 `agent-cc`（专注 CC V1/V2 与公共编排修复，通过 `trellis channel` 调度 Codex + 独立验证），只读检查工作区与 `trellis channel list` 后立即用 `SendMessage` 向 `agent-flower` 报到就绪，待接收 `agent-cc-find` 移交并报备拆批文件清单后开工。
- **`/flower-loop agy`**：确认本窗口为 `agent-agy`（专注 AGY V2 修复，通过 `trellis channel` 调度 Codex + 独立验证 + 登记包重建），只读检查工作区与 `trellis channel list` 后立即用 `SendMessage` 向 `agent-flower` 报到就绪，待接收 `agent-agy-find` 移交并报备拆批文件清单后开工。
- **`/flower-loop bootstrap`**：运行 `python3 .claude/skills/flower-loop/scripts/launch_flower_loop.py --mode print` 或阅读 `references/bootstrap-prompts.md`，输出一键拉起命令给用户。
