---
name: ftl-red-team
description: "调用物理只读红队 `ftl red-team` 执行写前设计评审或写后 Diff 审查：优先走异步可观测通信流（start/list/wait/status/send/recover），支持 TUI 围观保活、卡住/快超时自动介入、异构故障同构同模型降级引导与 2 轮硬停损分诊。触发：红队、red team、审一下设计、审一下改动、交叉审查、review diff。"
---

# `ftl-red-team` — 物理只读红队、异步观测通信与两轮硬停损

红队只负责**独立只读翻漏**，没有一票否决权；主 Agent 掌握**观测调度、双向沟通、自愈降级与分诊停损拍板权**，严禁前台黑箱干等，也严禁为了刷出 `VERDICT: PASS` 陷入无止境返工。

## 主 Agent 标准工作流（默认优先异步观测，告别前台黑箱卡死）

> **铁律**：除非是极短微改（<30 秒），**不要直接前台阻塞运行 `ftl red-team ...`**（宿主 UI 会把 stderr 折叠成静止灰框，用户体感卡死且主 Agent 无法中途纠偏）。默认严格按以下 4 步推进：

### Step 1：非阻塞启动并立即告知用户
```bash
# 写前设计评审
ftl red-team start --mode design --file <design.md> "Audit design against existing codebase"

# 写后 diff 审查（默认已信任目录走 hc 原版 TUI 可围观；未信任目录 auto 模式自动 0 秒切 headless 防卡死）
ftl red-team start --mode diff "Audit current workspace changes"
```
启动秒级返回后，**立刻用 1~2 行向用户同步**：
- 当前 `jobId`、所用异构/同构 Provider 与模式；
- 若输出包含 `ftl channel attach <name> --observe`，一并贴给用户方便随时实时围观（`Ctrl+\` 退围观绝不杀后台）；**若用户要求“让我围观下”，主 Agent 直接执行 `ftl channel attach <name> --split`（或 `--last --split`）在用户右侧秒级弹分屏，严禁在无头子进程中直接跑不带 `--split` 的 `attach`/`open`**。

### Step 2：分段 `wait` 观测与进度播报（自主调整等待窗口）
```bash
# 按改动规模与当前进度自主设置 --timeout <秒>（不传默认 45s；小改 30~45s、常规 60~90s、大 diff/复杂设计 90~120s，不超过宿主单次命令超时）
# 无论窗口设多长，一旦红队提前终结或触发主动介入提醒（卡住/阻塞屏/临近超时/工具过密），都会立刻提前返回，不会空等
ftl red-team wait <jobId> --timeout <sec>
```
- 返回 `STATE=RUNNING`：用 **1 句话**向用户同步当前耗时、工具进度与红队最新思考，然后继续下一段 `wait`（如需看原版 TUI 屏幕可调用 `ftl red-team status <jobId> --screen`）；
- 返回终态（`COMPLETED` / `FAILED`）：按退出码进入自愈或三分类分诊。

### Step 3：遇到 `STATE=ATTENTION_NEEDED` 主动介入通信与自愈
`wait` 会在以下 4 种异常信号出现时**立即提前唤醒主 Agent**，按类型精准处置：

| 提醒类型 (`attention.kind`) | 主 Agent 标准处置动作 |
| --- | --- |
| `trust_prompt` / `hooks_review` / `update_prompt` / `mcp_review` / `onboarding_prompt` / `api_key_prompt` / `permission_prompt` / `daemon_conflict`（显式 `--hc` 保活等待确认） | **不轻易丢掉 `hc` 围观**：先提示用户可执行 `ftl channel attach <terminal>` 完成一次确认（确认后原作业自动续跑）；若用户希望直接跳过或无人交互，主 Agent 执行 `ftl red-team recover <jobId> --headless` 立即自愈续跑（注：`auto` 模式已自动预检/自愈，Claude 只读模式默认带 `--permission-mode dontAsk`，Codex 只读模式按 `features list` 探测自动关闭 `hooks`、`in_app_updates` 与启动更新检查）。 |
| `approaching_timeout`（临近硬超时）或 `excessive_tools`（工具调用过密/疑似深挖跑偏） | **主动发消息收口/纠偏**：运行 `ftl red-team send <jobId> "请停止继续调用新工具或深挖，直接基于已查证的源码证据输出最终结论与 VERDICT"`（`hc` 模式实时注入 TUI；`headless` 模式自动基于同 `sessionId` 无缝 `--resume` 续接）。 |
| `stalled`（持续无新进展） | 运行 `ftl red-team status <jobId> --screen` 查看屏幕尾部：若只是慢思考可继续 `wait`；若卡在报错/死循环，用 `ftl red-team send` 干预或 `ftl red-team recover` 自愈。 |

### Step 4：异构未安装/故障自愈与同构同模型降级引导
- **零强制依赖（无异构 CLI / 无 `hc` 仍可用异步流）**：
  - 机器未安装异构 CLI（如 Claude 宿主下未装 `codex`）时，默认自动降级为**同构同模型**独立只读审查，并立刻在日志与异步 `notices` 播报原因（无需改配置）；
  - 机器未安装 `hc` 时，`ftl red-team start/status/wait/send/recover` 依然完全可用（底层自动以独立后台无头进程运行并通过 `sessionId` 通信，仅少了 TUI 围观）。
- 异构主选遇到**未安装、模型不可用、鉴权失败、额度耗尽、限流、网络异常或启动期崩溃**时，框架会**自动无缝降级为同构同模型**（继承当前宿主模型）独立只读审查，并在事件流明确播报；
- 若因显式锁定 `--provider`、超时或其他故障导致未自动恢复，**严禁静默跳过门禁**，必须读取输出中的 **`恢复引导`（`recoveryHint`）** 立即自愈或引导用户：
  - 超时但已留存 `sessionId` → `ftl red-team send <jobId> "停止调用新工具，立即基于已有证据输出最终审查结论与 VERDICT"`（秒级收口，不浪费已有分析）；
  - 异构未安装或模型/账号故障 → `ftl red-team recover <jobId> --homogenous`（一键切同构同模型独立只读审查，并向用户说明原因）；
  - 双端 CLI 均未安装或均不可用 → 提示用户安装至少一个受支持的 CLI 并运行 `ftl channel doctor` 检查登录与网络，暂停放行。

> **常用运维命令**：`ftl red-team list`（别名 `ls`，支持 `--active` / `--all` / `--limit`）只读列出当前与历史作业；`ftl red-team stop <jobId>` 安全终止作业并清理终端；第 2 轮复核可使用 `ftl red-team start --mode diff --resume last --context "Round 1 rejected as intentional: <摘要>" "Review only Round 2 fixes"`。

## 退出码处理（Fail-Closed）
- `0`：`VERDICT: PASS`（或带 `--allow-revise`；异步 `wait` 运行中心跳/提醒亦返回 `0` 并标注 `STATE`）；
- `2`：`VERDICT: REVISE` → 进入下方三分类分诊；
- `3`：`--interactive` 人工接管（未产出自动 `VERDICT`，**绝不可当作门禁通过**，需等待用户确认结果）；
- `10`（双端 Provider/模型/额度不可用或鉴权失败）、`12`（非法 VERDICT）、`13`（只读越界漂移）、`124/125`（超时）：**绝不静默跳过**，优先按 `recoveryHint` 自愈（如 `send` 收口或 `recover --homogenous`），无法自愈时如实向用户报告诊断信息。

## 主 Agent 强制分诊与 2 轮硬停损纪律

1. **三分类逐条核验（先读真实代码再定性，绝不照单全收）**：
   - **✅ 采纳**：真实用户路径可触发的 `P0` / `P1`（数据丢失、跨层契约断裂、回滚缺口、资源泄漏、误报/漏检、有害吞错兜底或显著过度防御膨胀）→ 修代码/删冗余 + 补回归测试；
   - **❌ 驳回**：假想本地攻击者（伪造本地状态、手工构造极端畸形语法）、过度防御、与上一轮意见左右互搏或正常产品权衡 → **不改代码**，记录 1 句驳回理由；
   - **📌 忽略 / 优先删简**：低优装饰性 `P2`（3 行内顺手改就改，否则跳过）；若为高确定性的 `P2 [BLOAT]`（删掉不影响真实外部边界安全），**优先做减法删简**，不留防御债务。
2. **第 1 轮直接停损条件**：若分诊后 **0 条可采纳的 P0/P1**，直接向用户汇报分诊结果并收口，**不跑第 2 轮**。
3. **第 2 轮封顶条件**：仅当第 1 轮确实改了代码时才跑第 2 轮，且必须附带 `--context` 列出第 1 轮驳回项；第 2 轮修完新引入的真 P0/P1 后**默认强制退出自动审查循环**（若有产品权衡直接请用户拍板）；仅在人工明确要求或确需针对末轮修补做收尾复核时，按需显式追加复核（循环内使用 `ftl loop red-team start --mode diff --force --context "<仅复核末轮修补范围>"` 覆写轮次上限，区别于放行提交门禁的 `ftl loop commit --force`）。
