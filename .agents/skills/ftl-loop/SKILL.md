---
name: ftl-loop
description: "显式触发的单任务挂机与多任务 DAG 自动推进循环（显式依赖、脏基线隔离、Open Questions 门禁、异步可观测红队与本地 commit-only 终态）。触发：自动推进、自动跑、挂机跑、批跑任务、auto loop、ftl loop、按队列执行任务。"
---

# `ftl-loop` — 极简原生任务循环与本地 `commit-only` 闭环

基于纯 Node.js 内置命令 `ftl loop`（状态存 `.trellis/.runtime/loop/state.json`，业务仓 `.trellis/scripts/` 保持 `0 KB`），同时支持**单任务显式挂机自动推进**（可先 `ftl task new <slug>` 建轻量任务目录再启动）与**多任务显式 DAG 队列批跑**，内置脏基线隔离、异步红队观测、压缩断点续跑与本地精确提交。

## 核心安全不变量

1. **脏基线隔离**：`ftl loop start` 记录工作区既有未提交改动（含预暂存文件）为 `protectedBaseline`，后续提交采用 `git commit --only` 严格排除受保护文件，且若基线文件发生漂移则拒绝提交；失败任务遗留改动自动晋升保护，绝不污染独立任务。
2. **空 PRD 与 Open Questions 前置门禁**：启动前自动扫描队列内各未完成任务的 `prd.md`：若 `prd.md` 缺失/为空骨架，或 `Open Questions` 存在未决问题，均以 `exit 2` 阻断，必须先补齐/向用户确认（显式豁免分别使用 `--allow-empty-prd` / `--allow-open-questions`）。
3. **显式 DAG 依赖与局部阻断**：支持 `--depends-on <child:parent>` 及 `task.json` `depends_on` 合并并自动检环；某项任务失败仅将传递下游标为 `blocked`，无依赖的并行任务继续推进。
4. **单项质量闭环、异步红队与停损规则**：
   - 默认不启用红队硬门禁：高风险任务由主 Agent 走异步 `ftl loop red-team start / wait / send / recover` 并按 `ftl-red-team` 三分类自行分诊（不硬卡提交；若在 `REVISE`/`PASS` 后任务改动快照又发生变化且未复核，或红队异常未出结论，CLI 会在状态与终态清单标出 `⚠` 供人工 push 前抽查）；
   - 显式加 `--require-red-team` 后，`ftl loop commit` 由 CLI 硬阻断未绑定有效 `diff PASS` 的任务（`design PASS` 不替代 `diff PASS`，代码变动后自动失效）；单任务 diff 红队默认最多 **2 轮停损**（`red_team.max_rounds` 默认 `2`），满轮仍为 `REVISE` 时停止推进交由用户人工裁决，仅人工明确授权时允许 `--force` 放行（`ftl loop commit --force`，兼容别名 `--allow-no-red-team`）；如需针对末轮修补显式追加复核，可使用 `ftl loop red-team start --mode diff --force` 覆写轮次上限；
   - 单测/构建失败通过 `ftl loop fail --retry` 独立计入修复预算上限；`send` / `recover` 严禁作用于已产出 `PASS`/`REVISE` 的终态作业。
5. **精确本地 `commit-only` 终态与活跃任务锁**：循环运行期间 CLI 自动锁定受管任务的手动 `ftl task complete/switch/clear/archive` 操作防止状态脱节；`ftl loop commit` 仅对当前任务自有改动范围（`--files` 仅允许在其内收缩，不得夹带未审查文件）执行本地 `git commit --only`（不传 `--no-verify`、不碰无关暂存），**严禁自动 `git push`、打 tag、发版或部署**。

## 标准推进命令

```bash
# 1. 启动单任务或队列（单任务可先 ftl task new <slug>；高风险批跑可加 --require-red-team）
ftl loop start <task-a> [task-b...] [--depends-on <task-b:task-a>] --max-fix-rounds 2

# 2. 幂等拉取 / 上下文压缩后断点续跑下一就绪任务（自动激活 .trellis/.current-task）
ftl loop next --json

# 3. 按需走 ftl-design（无歧义直接开工）→ 实现代码与单测 → ftl-check（明确缺陷按预算自动修并重检）→ 同轮自主 ftl-spec 评估

# 4. 需红队审查时走异步可观测流（绑定当前 diff 指纹，严禁前台黑箱干等）
ftl loop red-team start --mode diff "审查当前任务改动"
ftl loop red-team wait --timeout 60
# 遇阻塞屏 / 快超时 / 异构故障按提醒自愈（切勿改跑裸 ftl red-team 脱离循环状态）
ftl loop red-team send "请停止继续调用新工具，直接输出最终结论与 VERDICT"
ftl loop red-team recover --headless    # 或 --homogenous

# 5. 校验未通过时申请修复重试（超预算自动转 failed 并仅阻塞下游）
ftl loop fail --retry --reason "单测失败：xxx"

# 6. 验证通过后精确本地提交并标记任务完成（严禁自动 push；--require-red-team 人工裁决时用 --force）
ftl loop commit -m "feat(<scope>): <摘要>"

# 7. 随时巡检状态或安全停止/重置（自动回收活跃红队作业，绝不触碰已提交代码）
ftl loop status
ftl loop stop [--reset]
```

当 `ftl loop next` 返回 `completed` 或 `finished_with_blocks` 时，引擎会自动将本轮已完成任务归档至 `.trellis/tasks/archive/<YYYY-MM>/<id>/` 并做精确本地提交（`chore(task): archive completed loop tasks`，跳过 `.gitignore` 忽略与合并中场景、保留无关暂存/脏改动，失败/超时自动回滚且不阻塞终态收敛）；随后汇总已完成 commit（含带 `⚠` 未复核/异常标记的提交）、归档结果与阻塞原因，交由用户决定后续 `git push`。

> **多仓边界**：`ftl loop` 按单个 Git 仓库边界执行脏基线隔离与精确提交；在 Submodule 或“仓库清单 + 脚本”多仓工作区中如需批跑，请针对单个目标子仓分别执行（`--target <子仓路径>`）。
