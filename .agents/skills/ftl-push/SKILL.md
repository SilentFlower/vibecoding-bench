---
name: ftl-push
description: "按精确文件范围展示提交计划，经用户一次确认后默认执行 git commit + push（用户指定只提交、无远端或游离 HEAD 时仅本地 commit），严格隔离脏工作区、核查特殊 Git 状态与敏感文件，绝不误提无关改动、未经确认推送或绕过校验。兼容旧触发词 trellis-push（承接 0.6.14 首次升级提示）。触发：提交代码、commit、push、推送、ftl-push、trellis-push。"
---

# `ftl-push` — 精确范围提交与安全推送

按确认的精确文件范围一次完成提交与推送（支持按需降级为仅本地提交），既能在脏工作区安全隔离无关改动，又能拦住未经确认推送、误提交密钥与破坏性 Git 操作。

---

## 硬性安全边界（不可违反）

1. **未确认严禁写入，普通交互一次确认默认 `commit + push`**：展示精确提交计划时，默认动作为 `commit + push` 到当前分支对应远端（无远端、游离 HEAD 或用户明确要求“只 commit / 不推”时降级为 `仅本地 commit`）；**获用户一次确认后再执行计划中的 `git commit` 与 `git push`**；未确认前、`ftl loop` 自动批跑及批量静默提交场景严禁擅自 `git push`；严禁对 `main` / `master` 等受保护分支执行 `push --force` 或自动改写已推送历史。
2. **严禁盲目 `git add -A` / `git add .`**：工作区完全允许存在其他任务或用户未提交的 dirty/staged 文件；必须按精确文件路径 `git add -- <exact-files...>`，保留全部无关改动不动。
3. **禁止跳过校验、强制穿透 `.gitignore` 或提交敏感/临时资产**：严禁 `--no-verify` 绕过 Git hooks；严禁把 `.env`、私钥、凭据、调试日志、`.trellis/.runtime/` 或意外生成的 `__pycache__` 提进仓库；**若目标项目在 `.gitignore` 中忽略了 `.trellis/`，遇到 `ignored by .gitignore` 视为用户刻意本地保留，严禁擅自用 `git add -f .trellis/` 强制穿透**（防止把 `.trellis/.backup-*`、`.trellis/.template-hashes.json`、`.trellis/.runtime/` 等缓存备份一并提进仓库），应明确告知并跳过或请用户自行决定是否调整 `.gitignore`。
4. **未确认前不执行 Git 写入**：除非用户在同一轮指令中已明确授权直接提交/推送（如“直接提交并推送本次改动”；普通/小改及已获 `用户跳过` 直接执行，仅明确命中重大高风险且未跑红队也未跳过时先 1 句确认是否补跑，绝不自作主张开跑红队），否则先展示提交计划（动作、精确文件清单、保留的无关 dirty、关联任务归档结论、验证现状、commit message），获确认后再执行。

---

## 执行步骤

### Step 1：发现仓库边界与只读预检
1. 确定本次改动涉及的 Git 仓库根（父仓根，以及 `.trellis/config.yaml` 中声明的独立 Git / `submodule` 类型 package、`.gitmodules` 子模块或用户指定的子仓，同一 Git root 去重）；**若顶层工作区本身不是 Git 仓库（常见于“仓库清单 + 脚本”多仓聚合目录），跳过顶层 Git 命令，直接仅对各已检出的独立子仓操作**，未检出的声明包自动跳过。
2. 在每个候选仓库运行只读检查（已接入 `.trellis/` 的仓库必须一并运行最后一行，列出全部未完结任务并记下各任务的 `isCurrent`；当前任务指针为空不代表没有未归档任务）：
   ```bash
   git status --short --untracked-files=all
   git branch --show-current
   git remote
   git diff --stat
   git diff --cached --stat
   ftl task list --json   # 仅已接入 .trellis/ 的仓库
   ```
3. 检查是否存在**特殊 Git 状态**（任一命中必须先处理或告知用户，不可盲提交）：
   - **冲突未清**（`git ls-files -u` 非空）或正在 `rebase` / `cherry-pick` / `revert` 中 → 立即停止，交用户处理；
   - **游离 HEAD（detached HEAD）** → 停止推送，确认目标分支；
   - **已有就绪的 merge（存在 `.git/MERGE_HEAD` 且无冲突）** → 严禁套用 `git commit --only -- <files>`（merge commit 不能带 pathspec 且会提交整个索引）；仅普通提交模式允许收尾，必须先确认 `git ls-files -u` 为空、`git diff --cached --name-only` 与计划文件集合完全一致且无计划外预暂存文件，再执行无 pathspec 的 `git commit`，提交后用 `git rev-list --parents -n 1 HEAD` 确认具备双父提交（不自行发起、终止或解决冲突）。
4. **多仓拓扑分类与依赖排序**（在同一份提交计划中一次展示各仓精确文件清单与顺序，并一次确认，绝不在计划外静默运行生成脚本）：
   - **Git Submodule 模式**：**先子仓 commit/push →（如需要，执行受版本控制的本地确定性生成命令，如同步快照/索引）→ 后父仓更新 submodule gitlink 指针（及 `.trellis/spec/`）**；
   - **独立 Git 子仓 / 仓库清单 + 脚本模式（Polyrepo）**：各受改动子仓**独立 commit/push**，**不要**回父仓更新 gitlink 指针；仅在本次实际改动了仓库清单/同步脚本或 `.trellis/` 时才提交父仓；
   - **顶层非 Git 仓多仓工作区**：跳过顶层，仅对有改动的目标子仓逐一核验、展示计划并按序提交。

### Step 2：划定精确文件范围与敏感项扫描
把工作区全部变动分为三类，逐项核对：
- **本次计划提交（`planned`）**：确实属于当前任务/改动意图的精确文件路径。对每个**关联任务**（本轮改动所属、或其目录文件已落在 `planned` 内的 `in_progress` 任务）逐个写明归档结论：
  - **收尾归档**：**固定写出该精确任务 `<id>`** 及「确认提交时同步执行 `ftl task complete <id>` 归档至 `.trellis/tasks/archive/<YYYY-MM>/<id>/` 并随本次 commit 一并入库」（**未获确认前绝不提前写盘执行 `ftl task complete`**；若该任务目录被 `.gitignore` 忽略，注明仅磁盘归档、不入库）；
  - **阶段性保留**：明示保留 `in_progress`、暂不归档，并附 1 句剩余工作；
  - 是否收尾按任务目标与剩余工作判断，`prd.md` 勾选框常未回填，仅作参考；
- **原样保留（`retained`）**：用户或并行任务留下的无关 dirty / untracked 文件（绝不纳入暂存区）；
- **需拦截/清理项**：疑似 `.env`、token/密钥、临时调试文件、意外产物（发现立即提示，绝不静默提交）。

同时如实记录当前**验证现状**，并对非微改复核**红队审查状态**（均按实情写，绝不伪造通过）：
- 若改动明显涉及逻辑且完全未跑过测试，先提醒或补跑对应测试；
- **对齐 `ftl-check` 红队判定（不重复堆砌规则）**：核对本次 `planned` 计划文件是否与 `ftl-check` 判定一致（若跳过 `ftl-check` 或判定后又有新改动，按 `ftl-check` 实质高风险口径补判）；若已有 `用户跳过` 则直接沿用、不再重复追问。仅存在明确且成规模未审的重大高风险改动且用户未跳过红队时才停步提醒补跑（若用户已说“直接提交”则 1 句确认“补跑红队还是直接提”，**绝不自作主张开跑**）；小改沾边或拿不准的灰区不擅自开跑——普通交互在 Step 3 `红队审查` 栏顺手标出交用户随提交计划一次拍板，已获“直接提交”授权时直接沿用授权提交并在提交结果中简述 1 句灰区说明——**绝不静默隐去红队状态，也绝不对单点小修/低风险改动乱卡单**。

### Step 3：展示提交计划（如尚未获明确直接授权，或存在未审重大高风险待确认）
```markdown
## 提交计划（<分支名>）

- **动作**：commit + push 到 <remote>/<branch>（如仅需本地提交请说明；无远端或游离 HEAD 时写“仅本地 commit”）
- **计划提交文件（N 项）**：
  - `path/to/file-a`（新增/修改/删除）
  - ...
- **保留不动的工作区改动**：<路径列表，或“无”>
- **任务归档**：<无关联任务可省略；有则逐个必填 `收尾归档 <id>` / `阶段性保留 <id>（剩余：<1 句>）`>
- **验证现状**：<真实命令与通过结果，或注明未跑项>
- **红队审查**：<微改可省略；非微改填 `无需（1 句理由）` / `已审（<jobId> + 结论）` / `未运行（灰区：<原因>，直接提还是补跑？）` / `用户跳过`>
- **Commit Message**：
  `<type>(<scope>): <简明说明 Why 而非堆砌文件名>`
```

### Step 4：执行前复核、任务归档、精确暂存、提交与推送
0. **执行前二次状态复核与收尾任务归档**：按序执行每个仓库前，复核当前分支、`HEAD`、计划文件与计划外 `staged` 集合未偏离已确认计划。**在任何归档、暂存或提交写入之前（含 `git commit --only` 与已就绪 merge 收尾），关联任务必须已有归档结论，跳过 Step 3 时也不例外**：
   - **计划已写明**：照已确认计划执行；
   - **用户已直接授权提交本轮改动、未展示计划**：按 Step 2 自行判定，确属收尾则直接归档并随本次提交入库，不再追问，在提交结果中写明 `<id>`；拿不准则保留 `in_progress` 并说明。用户限定的文件或仓库范围始终优先；
   - **已展示的计划漏写收尾归档**：补列 `<id>` 与归档路径，重新请用户确认一次，严禁自行追加到已确认范围之外；
   - **执行归档**：先复核 `ftl task list --json` 中 `<id>` 仍为 `in_progress` 且 `isCurrent` 与预检时一致（不一致说明另一窗口可能已切换或接手该任务，立即停下重新确认；严禁运行无参裸 `ftl task complete`；运行中 `ftl loop` 托管的任务由循环自行归档，不在此处理），再显式执行 `ftl task complete <id>`（将 `task.json` 置 `completed`、当前指针指向它时一并清理，并移入 `.trellis/tasks/archive/<YYYY-MM>/<id>/`；任一归档报错立即中止、不执行提交，并列出已归档的任务）；
   - **归档后暂存**：将归档新路径一并纳入本轮精确暂存（若原 `.trellis/tasks/<id>/` 此前已被 Git 追踪，同时执行 `git add -u -- .trellis/tasks/<id>` 记入删除/重命名；若该任务目录被 `.gitignore` 忽略则仅磁盘归档，严禁 `git add -f`）；
   - **多仓本地生成命令**：若多仓计划包含本地生成命令，前置仓完成后运行该命令并立即重验后续仓预计文件与 dirty/retained 基线，出现计划外改动立即停手重新规划。
1. **当工作区无无关预暂存文件时**：
   ```bash
   git add -- <exact-existing-or-modified-files>
   git rm --cached / git add -u -- <exact-deleted-files>   # 仅涉及删除时
   git diff --cached --stat
   git commit -m "<message>"
   ```
2. **当索引中已存在需保留的无关 staged 文件时**：使用隔离路径提交，避免吞掉别人的暂存区（**注意：若存在 `.git/MERGE_HEAD` 则不可使用 `--only -- <files>`，须先处理索引或交用户确认**）：
   ```bash
   git commit --only -m "<message>" -- <exact-tracked-planned-files>
   ```
   （若同时包含新建未追踪文件，须先向用户说明现有预暂存冲突，避免破坏他人索引）。
3. **验证本地提交结果**：运行 `git show --stat --oneline HEAD` 与 `git status --short`，确认提交文件集合与计划 100% 一致，且原有计划外 `staged` 文件保持原状；若为已就绪 merge commit，额外运行 `git rev-list --parents -n 1 HEAD` 核对双父提交与首父文件集合。
4. **按确认计划推送（已确认动作含 `push` 时执行；用户指定只提交、无远端或游离 HEAD 时跳过）**：
   - 新分支首次推送：`git push -u <remote> <branch>`（默认 `origin`）；
   - 已有上游追踪分支：`git push <remote> <branch>`；
   - 遇到远端拒绝（non-fast-forward / 分支保护 / 鉴权失败）时**立即停止并如实报错**，绝不自动 `rebase` 或 `--force`；
   - **多仓失败止损**：多仓有序执行中任一前置仓提交、生成或推送失败，**立即停止后续仓库**，保留已成功状态并如实汇报恢复位置。
5. **未展示过计划时补列清单**：用户直接授权、没看过 Step 3 计划就提交的，提交/推送后的第一次回复必须补列实际提交清单，不等后续发版或部署结束。内容以 `git show --name-status --format=%h HEAD` 的真实输出为准：提交号与推送目标、逐个文件（新增/修改/删除）、保留不动的改动、任务归档结论、验证现状与 Commit Message；多仓逐仓列出，超过 20 个文件可按目录归并并标明数量，不得只写“N 个文件”。

---

## 反模式（必须避免）
- ❌ 未经用户确认擅自执行 `git commit` 或 `git push`，或在用户明确要求“只 commit 不推”时仍顺手推送；
- ❌ 嫌麻烦执行 `git add -A` 把旁人的修改、本地配置或临时脚本一并提交，或因 `.trellis/` 被忽略而擅自执行 `git add -f .trellis/`；
- ❌ 使用 `git commit --amend` 或 `git push --force` 掩盖错误；
- ❌ 在 commit message 中只写 `update files` 而不写清楚改动的意图与影响；
- ❌ 重大高风险未审改动在提交计划中静默隐去红队状态，或对单点小修/低风险改动死卡行数乱拉红队。
