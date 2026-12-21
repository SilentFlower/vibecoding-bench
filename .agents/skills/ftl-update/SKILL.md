---
name: ftl-update
description: "手动检查和执行单项目或父目录下多个项目的 flower-trellis 框架升级与追平（含 0.6.x → 1.0 事务迁移、脏仓交集核对与魔改归档）。仅用于更新/升级 flower-trellis 框架本身；严禁用于项目发版、release、打 tag、npm publish 或修改 package.json 版本号（那些属于项目发版流程，应走 `ftl spec find \"发版\"`）。触发：升级 flower-trellis、更新框架、自更新、批量更新项目、ftl update、ftl self-update。"
---

# `ftl-update` — 框架自升级与项目追平

仅用于用户主动要求检查或升级已安装的 `flower-trellis` 框架及项目受管资产。`SessionStart` 自动提示的 `snooze`、`skip` 或 24h 冷却只控制不主动打扰，**不阻断用户显式要求升级**。

> **负向边界（严禁误触）**：本 Skill 不是项目发版入口。用户说“我想发版了”“release”“打 tag”“npm publish”“修改 package 版本号”时，**禁止使用本 Skill**，应先运行 `ftl spec find "发版"` 按目标项目发布 SOP 处理。

## 执行步骤

### 1. 确认范围与人工检查（强制刷新远端证据）
- **单项目**：直接定位目标目录；**父目录批量升级**：先运行 `ftl update-all --root <dir> --dry-run` 清点已安装项目，再逐项核对（批量命令会整项目跳过脏 Git、活动任务与非 Git 目录，这些 `skipped` 只是保守门槛，不等于不能升级）。
- 检查 `ftl` / `flower-trellis` 是否可执行；若 CLI 缺失，如实告知用户安装引导，不盲猜版本号安装。
- 对目标项目运行人工检查（绕过提示节流并刷新远端）：
  ```bash
  ftl self-check --json --manual --force-remote --target <target>
  ```
- 按返回状态处置：
  - `update_available`：展示当前版本、推荐版本、release notes 摘要与推荐命令；
  - `project_out_of_sync`：展示本机 CLI 与项目版本差异及推荐同步命令；若项目版本**高于**本机 CLI（`ahead`），`ftl self-update --project-only` 会被拒绝降级，应先升级本机 CLI；若为跨预发布通道（`cross_channel`），须经用户显式确认后再切换；
  - `up_to_date`：说明版本记录一致（不代表受管文件未被本地修改）；
  - `project_unknown`：说明项目版本证据缺失，先核对 `.trellis/.version` 与 `.flower/plugin-lock.json`（若为未初始化分支/worktree 按需 `ftl init`），**绝不用本机 CLI 版本替代项目安装证据**；
  - `disabled` / `offline` / `skipped`：如实说明原因，**严禁直接修改 `.flower/update-check.tmp` 或用 `ftl update-check reset` 伪造可执行状态**。

### 2. 写前授权与脏仓 / 活动任务交集核对
- **区分意图**：用户仅询问、查看或对比版本时，只展示检查结果并等待确认；用户明确要求执行升级时，该授权覆盖指定范围内的安全升级，不对每个项目重复追问 `safety.reasons`。
- **透明预览与交集核对**（尤其是 `dirty_worktree`、`active_task`、`not_git_repo` 或 `update-all` 跳过的项目）：
  ```bash
  # 常规 ftl update 预演
  ftl update --dry-run --json --target <target>

  # 计划执行 ftl self-update / ftl update-all 时，必须带 --force 对齐其真实覆写/归档集合
  ftl update --force --dry-run --json --target <target>
  ```
  读取三栏计划（新增/更新、自动清理、保留/归档），并与目标仓库当前 `git status --porcelain` 及活动任务路径求交集：
  - **无路径交集**：说明不会覆盖当前未提交业务改动或任务文件，可执行与预演模式一致的 `ftl update --target <target>` 或 `ftl self-update --target <target> --yes`（如只需追平项目版本且项目未领先本机 CLI 时可加 `--project-only`）；
  - **存在真实路径交集、预演失败或归属不明**：仅停下该受影响项目，向用户列明具体冲突路径（虽 `--force` 仍会将魔改受管文件归档至 `.trellis/.legacy-preserved/`，仍严禁在未确认前直接覆盖工作区正在改的文件），其余无冲突独立项目可继续。

### 3. 执行升级、升级后治理与统一提交
```bash
# 单项目常规同步或 0.6.x → 1.0 五步事务迁移（异常自动回滚）
ftl update --target <target>

# 全局自更新 CLI 并同步当前项目
ftl self-update --target <target> --yes

# 批量发现并更新同一根目录下的干净项目
ftl update-all --root <workspace-root> --yes
```
- **单项目升级后同轮治理与提交**（跨目录升级时全程继承同一 `--target <target>`，绝不误操作当前工作目录）：
  1. 立即核对输出中的 `spec_health` / `Spec 体检提示`、`unarchived_completed_tasks` / `任务清理提示`（以及本次是否新生成 `.trellis/.legacy-preserved/` 魔改归档）；
  2. **若存在 Spec 错误或警告** → **同轮直接加载 `ftl-spec` 对 `<target>` 执行 `prune` 模式**（`ftl spec lint --target <target>`）：纯机械病灶（死路径/断链/静态目录树/硬编码行号/无专属条款的 0.6 遗留通用思考模板）直接原地清理；涉及现行有效条款大范围合并或无替代删减时，先列简短「条款去向对照」交用户确认，绝不只留一句“如需清理随时说一声”；
  3. **若存在已完成未归档任务（`status === "completed"`）** → 顺手执行 `ftl task archive --completed --target <target>` 归档（绝不触碰仍在进行中的未完结任务）；
  4. 最后按 `ftl-push` 在 `<target>` 仓库将**本次受管升级文件与同轮 Spec 清理 / 已完成任务归档变动**分组展示在同一份精确提交计划中，经用户一次确认后合并执行（默认 `commit + push`，用户要求拆笔或仅本地 commit 时按指令执行）。
- **批量升级后**：仅在用户明确要求升级且未排除提交时，按所属 Git 仓库精确本地提交已证明属于本次升级的受管路径，完整保留其余脏改动与活动任务，绝不擅自推送，也不在批量无人值守场景跨仓自动修改各业务仓 `.trellis/spec/`；汇总各仓的 Spec 告警与待归档任务供用户按仓处理。

## 安全红线
- 升级绝不触碰 `.trellis/spec/`、`.trellis/tasks/` 与用户自建 Skill/Agent；首次 `0.5.x`/`0.6.x` → `1.0` 迁移会将历史 `.trellis/workspace/` 日记安全归档至 `.trellis/.legacy-preserved/`（常规 1.0 升级保留新笔记）；
- 首次从 `0.6.x` 升至 `1.0` 后，按需提示用户清理旧全局包 `npm uninstall -g @mindfoldhq/trellis`，Java 项目按需执行 `ftl plugin add flower/java-maven`；
- 绝不在本 Skill 中执行 `npm run release`、打 tag、publish 或改动项目 `package.json` 版本号。
