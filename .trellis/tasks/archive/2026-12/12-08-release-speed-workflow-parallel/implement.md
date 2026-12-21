# 发行三期提速实施计划

## 实施顺序

1. **演练分级**（`verify_database_compatibility.py`）：实现合同比对与 4／8 来源选择，完成事件写 `source_policy` 和来源数，证据文件不加字段；单测覆盖合同一致、任一库不同、最新发行缺少合同字段、历史不足 4 个。
2. **两个角色并发封装**（`manage.py build`）：Buildx 下并发启动 `control` 与 `account`，失败时终止另一方；单测用伪造命令验证并发启动、失败收口和清单字段与串行一致。
3. **工作流并行**（`v3-release.yml`）：合同单测后台化并在登录 GHCR 前收口；AGY 验收构建后转入后台，与旧库演练并发，推送前收口；收口步骤输出日志与等待耗时事件。
4. **缓存键**（`action.yml`）：去掉源码哈希，保留恢复前缀与旧键兼容。
5. **项目库 registry 缓存**：待用户决定，未实施（需把登录 GHCR 移到构建前并新增缓存镜像包，收益不确定）。
6. **lld 链接**：取消。Rust 1.96 官方镜像默认已用自带 rust-lld。
7. **规格与手册**：`.trellis/spec/platform/deploy/platform-online-update.md` 的发布流水线合同、演练分级规则与耗时事件；`deploy/flower2api/SYSTEM-UPDATES.md` 的提速章节。

## 验证

```bash
PYTHONPATH=services/orchestrator:deploy/flower2api .venv/bin/python -B -m unittest discover -s deploy/flower2api -p 'test_*.py'
python3 deploy/flower2api/verify_release_tests.py --python .venv/bin/python
```

- 本机用合成历史（`--history-root`）分别验证合同一致与不一致时的来源数。
- 本机 `manage.py build` 在 Buildx 下实测并发封装，核对清单字段与串行一致、镜像可通过 `verify_agy_images.py`。
- 工作流语法用 `actionlint`（如本机可用）或 GitHub 校验；真实提速需在可信分支手动发布一次后对照逐段耗时，属于上线后验证，由用户触发发布。

## 回退点

- 每一步单独可回退；演练分级可把 `UNCHANGED_SOURCES` 设为 8 恢复全量。
