# 主控发布与交接

正式 Flower Loop 内，用户已把当轮发布交给 `agent-flower`。主控作为发行发起人，决定发布哪些已验证的修复、版本号和完整中文说明，自行完成批次确认、Git 推送、CI 触发与核验。预览用于同步信息。用户负责生产升级。

构建、签名和交付遵循 `deploy/flower2api/SYSTEM-UPDATES.md` “构建与手动发布”和 `.trellis/spec/platform/deploy/platform-online-update.md` “构建与手动发布解耦及 v3 升级连续性”。手动工作流由主控通过 CLI 调用。只读巡检、演练、单纯团队配置改动，以及用户明确只修、暂缓或取消的批次均跳过发布。演练使用合成材料和替身命令。

## 冻结发布内容

1. 主控按实际影响、验证结果和共同依赖选择可一起发布的修复。从已验签的 `updates/v3-migrations` 目录和发行清单取得最近平台版本与实际源码。以目标远端分支的候选 SHA 核对上次发行以来的提交和文件，确认本批业务提交均已包含。区分用户可见改动、维护项、迁移和安装注意事项。排除无关工作和别人的未提交文件。
2. 主控确定版本和完整中文说明，列出候选 SHA、分支、验证状态和升级注意事项。修复递增补丁版本，功能递增次版本。主控对照实际差异确认后直接推进。范围内的版本或内容变化由主控更新预览、补足验证并重新核对，免去用户审批。
3. 写入 `deploy/flower2api/platform-release.json`，用 `platform_version.read_version` 校验。完成受影响用例及 `python3 deploy/flower2api/verify_database_definitions.py`。主控仅提交和推送本批发行材料。已有发行提交按 SHA 复核后复用。复查候选到最终提交的实际差异。
4. 确认目标仓库为 `SilentFlower/vibecoding-bench`。以下以项目的 `flower2api` 分支为例。`revision` 取已核对的最终发行完整 SHA。触发前重新核对远端引用和已有批次。

```bash
repo=SilentFlower/vibecoding-bench
branch=flower2api
git ls-remote --exit-code origin "refs/heads/$branch"
gh run list --repo "$repo" --workflow v3-release.yml --branch "$branch" --commit "$revision" \
  --event workflow_dispatch --json databaseId,attempt,headSha,status,conclusion,url
```

## 同一批次只发布一次

- 远端 SHA 偏离时先查新增差异。同范围变更由主控重新冻结候选。无关变更保持隔离。只读检查已有运行的 `jobs`，区分平台发行、独立内核和跳过的任务。同批已启动就跟踪原运行。已发布则直接核验。失败或返回不明时先查原运行、已上传的制品与签名目录。禁止盲目重复触发。
- 对核实后的新平台批次执行一次 `gh workflow run v3-release.yml --repo "$repo" --ref "$branch" -f publish=true`。平台发行留空 `kernel_source_sha`。从返回链接确定 `run_id`，缺链接时对照触发前后的运行号、事件、分支和来源。归属不清时先核对。分支推送产生的构建检查与正式发行分别记录。
- 立即查本次运行。若本次新触发的运行 `headSha` 偏离，尝试取消该次运行并核实远端实际状态。主控跟踪到结束，确认平台发布步骤实际成功。监视命令断开时继续查同一运行。失败时报告失败步骤、已完成的副作用和恢复办法。

```bash
gh run view "$run_id" --repo "$repo" --json databaseId,attempt,headBranch,headSha,event,status,conclusion,jobs,url
gh run watch "$run_id" --repo "$repo" --exit-status
```

## 只读核验并交接

从已核实的最终运行取 `attempt`。检查 GitHub Release 的标题、标签、目标、说明和附件。使用部署信任的公开验签值 `V3_SYSTEM_RELEASE_PUBLIC_KEY`。私钥只留在 CI。用同一目录提交下载索引和签名，在全新临时目录里核验。

```bash
tag="system-ci-${run_id}-${attempt}"
gh release view "$tag" --repo "$repo" --json tagName,name,isDraft,targetCommitish,body,assets,url
(
  set -euo pipefail
  evidence="$(mktemp -d)"
  catalog="$(gh api "repos/$repo/git/ref/heads/updates/v3-migrations" --jq .object.sha)"
  for file in index.json index.sig; do
    # Contents 可能转换二进制字节，按固定提交取得 Git 对象并核对原始内容。
    blob="$(gh api "repos/$repo/contents/$file?ref=$catalog" --jq .sha)"
    gh api "repos/$repo/git/blobs/$blob" --jq .content | base64 --decode > "$evidence/$file"
    test "$(git hash-object "$evidence/$file")" = "$blob"
  done
  gh release download "$tag" --repo "$repo" --dir "$evidence" \
    --pattern 'system-release.*' --pattern 'v3.json' --pattern 'database-*.json'
  git show "$revision:deploy/flower2api/platform-release.json" > "$evidence/platform-release.json"
  PYTHONPATH=services/orchestrator:deploy/flower2api python3 -B .agents/skills/flower-loop/scripts/verify_release.py \
    --directory "$evidence" --tag "$tag" --revision "$revision"
)
```

核对大包名称、字节数及可用的附件摘要。脚本输出的是已签名的预期大包信息。只有实际比对过的项目才能报告通过。发布成功、验签待核对和线上已安装是独立状态。

**交接后结束。** 交付版本、完整 SHA、运行链接、发行链接、验证范围、签名结果、变更说明和升级注意事项。待用户决定并执行生产升级。用户升级后提出回归请求时，按[只读巡检](monitoring-and-upgrade.md)核实新节点、在途会话与错误分布。
