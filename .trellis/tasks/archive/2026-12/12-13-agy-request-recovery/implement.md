# 执行与回归

## 同一次交付

- [x] 用现有夹具先复现两个故障。覆盖稳定显示、慢图、多图、重绘不推进、无关终端输出，以及首次身份核验失败后重读同一结果。核对修复前的重绘数、刷新调用数和实际业务投递数。
- [x] 在 agy_auth.py 的原刷新操作内复用现有对账路径。核对身份、代次、轮换材料、原操作唯一性、并发等待、启动时恢复及明确拒绝。
- [x] 在 AGY V2 的 tui_history.py 和 interactive.py 调整附件确认与写前恢复。核对 tui_supervisor.py 和网关发送前拒绝的收口，确保原作业释放后下一请求能继续。观察热进程、历史导入、附图工具回填、前轮有图本轮纯文的差异。
- [x] 核验两种错误的受控诊断及已有网关投影。用一次组合回环让凭据暂时核验失败，再让附件栏停滞，核对模型收件只有一次、附件数量及顺序、会话连续性和后续重试。覆盖 Gemini 与 Messages。
- [x] 重建双核登记包。同步 services/orchestrator/agy_kernel_release.py 和 deploy/flower2api/SYSTEM-UPDATES.md 的 V2 登记摘要、归档大小与摘要。保留 V1 的 3184a90c 前缀并核对完整摘要。按变更复核规格、验证结果与差异范围。

## 本地验证

当前基准为 807e826cb。系统 GCC 补丁版本 24.04.2 会改变 V1 二进制。已从 Ubuntu 索引按包摘要核验 13.3.0-6ubuntu2~24.04.1 的 gcc-13-x86-64-linux-gnu、cpp-13-x86-64-linux-gnu、libgcc-13-dev，解包至 /tmp/agy-compiler-baseline-8paKZjIh/compiler。通过子进程 PATH 使用该工具链时现有正式归档校验通过，长度 350082 字节。若临时目录失效，在独立目录按该版本重建。

```bash
export PATH="/tmp/agy-compiler-baseline-8paKZjIh/compiler/usr/bin:$PATH"
export PYTHONPATH=services/orchestrator:deploy/flower2api
.venv/bin/python -B -m pytest -q services/orchestrator/test_agy_auth.py services/orchestrator/test_agy_auth_api.py deploy/flower2api/test_agy_artifact.py
.venv/bin/python -B -m unittest discover -s services/orchestrator
.venv/bin/python -B -m unittest discover -s deploy/flower2api
python3 -B deploy/flower2api/agy_artifact.py prepare-registration --directory "$(mktemp -d)"
(cd services/gateway && cargo fmt --check && cargo test --locked agy)
git diff --check
```

以固定 1.5.20 执行体和合成账号进行断网回环，在工作进程里观察恢复前后原生输入。区分实际回环和注入故障的结果。按受影响层补跑相关检查。已有制品身份检查继续生效。回退以同批实现和登记文件为单位。
