# Codex Flower 团队

## 单主控启动与发行交接

### 1. 适用范围

调整仓库级 `.agents/skills/flower-loop/`、`.codex/agents/agent-*.toml` 或发行核验入口时适用。以下命令从仓库根目录执行。

### 2. 命令签名

```bash
python3 .agents/skills/flower-loop/scripts/launch_flower_loop.py --mode print --role patrol
PYTHONPATH=services/orchestrator:deploy/flower2api python3 -B .agents/skills/flower-loop/scripts/verify_release.py \
  --directory "$evidence" --tag "$tag" --revision "$revision"
```

### 3. 行为约定

- 启动器默认打印一条 `codex --cd` 命令。运行方式为 `single`、`tmux`、`wt`。将字面量 `$flower-loop`、角色和 `--request` 作为单个提示传入。
- `flower` 由主会话承担。全量只读巡检用 `patrol`，按领域选择 `cc-find`、`agy-find`。授权修复按领域交给 `cc`、`agy`。子角色沿用会话权限。主控按[线上入口](../deploy/remote-deploy.md)取数，只分发脱敏证据。
- `$flower-loop` 和 `$flower-loop flower` 默认从巡检推进到可复现缺陷的修复与发版。用户将本轮范围内的分工、实现、验证、提交、推送、版本号、发行内容和发版时机交给主控决定。用户指定只查时止于归因。证据不足的样本单独跟进。
- Flower 直接分工，修复者自审，主控复核并验证。默认跳过 Trellis 任务链。只在发现可复用的新约定或回归条件时按 `trellis-update-spec` 的方法更新规范，核对后回到 Flower。业务提交只含本批验收路径，排除 `.trellis/tasks/`。发行准备只交付本批发行材料。
- 正式 Loop 的发行发起人为 `agent-flower`，由主控按[平台发行约定](../deploy/platform-online-update.md)核对候选 SHA、变更和版本说明，展示后直接执行。核验器使用部署信任的 `V3_SYSTEM_RELEASE_PUBLIC_KEY` 和本地材料，按标签定位目录项，核对来源、更新说明、清单与迁移证据。发行大包按输出的预期信息另行比对。生产升级由用户控制。

### 4. 校验与错误处理

| 场景 | 处理 |
|---|---|
| 旧会话缺少角色类型 | 按对应角色文件向普通子线程派单，说明映射 |
| 同一轮追加已复现故障 | 主控决定合批或另发，自行复核变化与最终版本说明 |
| 仅巡检、演练、更新团队配置或用户暂缓发布 | 保持指定范围，跳过正式发版 |
| 缺少所选终端 | 报告启动失败，可改用当前终端 |
| 工作区有其他任务或旧提交等待已取消 | 核对文件归属、当前授权及远端 SHA。复用已完成的工作，保留其他任务进度。旧等待不提供授权 |
| 签名错误、目标缺失、源码或附件漂移 | 核验以非零状态退出，核对原批次的材料和状态 |

### 5. 使用示例

在 Codex 中输入 `$flower-loop patrol`，用 `/subagents` 查看子线程。直接在 Shell 中写双引号会展开变量，改用 `codex '$flower-loop patrol'`。同批发布请求返回不明时先查原运行，避免重复发布。

### 6. 必需测试

执行 `PYTHONPATH=services/orchestrator:deploy/flower2api .venv/bin/python -B -m unittest discover -s .agents/skills/flower-loop/scripts`。核对四个角色、含空格路径及提示原文、单主控参数、终端缺失、同批重复验签、错误来源和篡改附件。

用同一组已复现故障和待核实样本演练正式 Loop 与 `patrol`。前者由主控选择批次、确定更新说明并直接发布，后者只返回归因。验证范围内新增修复时主控自行重核版本，发版至验签交接期间用户审批次数为零，生产写入次数为零。加入无关任务、已推送修复和已有规范覆盖的告警，核对任务文件保持原状、同一修复只提交一次、单次告警只进报告。用合成材料验收发布交接。
