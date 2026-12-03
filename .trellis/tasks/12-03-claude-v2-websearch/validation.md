# Claude V2 WebSearch 验收

独立检出为 `/root/project/flower2api-websearch`，当前分支 `feat/claude-v2-websearch`。基线是 `origin/flower2api` 的 `7f7c5966418fe594c7db23698802ae6a34b7bd7f`，该提交的 `deploy/flower2api/platform-release.json` 记录版本 `v1.51.0`。

## 改动范围

- 网关在公开 Messages 路径识别 WebSearch 独立子请求，包括当前主体的原会话账号和入口账号授权检查。原主轮的客户端工具 ID、账本及回填使用现有路径。
- 账号发送器为本人本轮创建短期独立 PTY 进程。受信会话 Mod 用原版 `$.tool.call` 执行内置 WebSearch。出站模块只许可该进程的一笔匹配账号、模型、查询和工具声明的原生 HTTPS。
- 账号事件源比对实际工具回执、同进程上游响应和实收用量，再通过已有 Messages 投影输出 JSON 或 SSE。真实工具错误保留调用 ID 和原码，服务拒绝和缺失回执沿 V2 错误路径返回。

## 环境和构建

外层、内层均使用原版 Linux x64 Claude Code 2.1.293。`/cli` 来自工作区下 `.git/flower-websearch-cli` 的本地只读挂载。已有 2.1.321 安装档案供共用夹具检查 CLI 目录，搜索场景固定选择 2.1.293。二进制分布在 `版本号/node_modules/.bin/claude`，同级版本目录有 `.ready`。夹具会核对实际运行程序的版本、SHA-256 和 PTY 进程身份。

2.1.293 的 SHA-256 为 `8968405e26db478af44eabc4635ab5ca557057b702a54460a59c13e1b253e978`。

本地账号测试镜像 `flower2api-fast-candidate-account:implemented` 的 ID 为 `sha256:7a3df1a1526af428aa8b71706e8efa78a70c660b6e4e6194d74f0a49b66fbc18`。它提供 Python、账号 Guard 和验证依赖。入口脚本从只读检出向每个临时容器安装本次账号代码。模型、凭据和数据都由回环夹具提供。公开 Messages 的请求来自真实外层 PTY。测试观察器记录原生网络响应，JSON、非法声明和异主体场景在同一次实际客户端请求上替换相应参数。

```bash
cd /root/project/flower2api-websearch
npm --prefix apps/web ci --offline
npm --prefix apps/web run build
mkdir -p .git/flower-websearch-build
docker run --rm --pull never --network none \
  --mount type=bind,source="$PWD",target=/checkout,readonly \
  --mount type=bind,source="$PWD/.git/flower-websearch-build",target=/build \
  --mount type=bind,source=/root/.cargo/registry,target=/usr/local/cargo/registry,readonly \
  --workdir /checkout/services/gateway \
  -e CARGO_TARGET_DIR=/build -e CARGO_PROFILE_DEV_DEBUG=0 -e CARGO_BUILD_JOBS=4 \
  --entrypoint cargo rust:1.96.0-slim-bookworm build --offline --locked --features v3-verification --bins
```

## 复跑公开入口

```bash
cd /root/project/flower2api-websearch
run_websearch_pty() {
  docker run --rm --pull never --network none \
    --mount type=bind,source="$PWD",target=/checkout,readonly \
    --mount type=bind,source="$PWD/.git/flower-websearch-cli",target=/cli,readonly \
    --workdir /checkout --entrypoint python3 flower2api-fast-candidate-account:implemented \
    deploy/flower2api/verify_tui_websearch_pty.py "$@"
}

run_websearch_pty --case sse \
  --gateway /checkout/.git/flower-websearch-baseline/bin/claude-code-gateway \
  --sender /checkout/.git/flower-websearch-baseline/bin/account-sender \
  --baseline-source /checkout/.git/flower-websearch-baseline

for scenario in sse json zero zero-json allow block allow-path block-path max invalid-domains invalid-max disabled overflow \
  unavailable unavailable-no-request-id empty foreign revoked provider-http-error missing-receipt incomplete-receipt cancel; do
  run_websearch_pty --case "$scenario" \
    --gateway /checkout/.git/flower-websearch-build/debug/claude-code-gateway \
    --sender /checkout/.git/flower-websearch-build/debug/account-sender || exit 1
done
```

`.git/flower-websearch-baseline` 下两份二进制和账号事件源来自上述基线。基线记录位于 `.git/flower-websearch-baseline-final.log`。本轮 22 个候选场景和监督脚本的 `path`、`zero`、`empty`、`providererror0`、`providererror1` 均通过。原始日志、复跑输出及源码 SHA-256 摘要位于 `.git/flower-websearch-zero/`，合并记录为同目录的 `summary.json`。

| 场景 | 核对项 |
| --- | --- |
| 基线 `sse` | HTTP 422 `direct_input_unsupported`，搜索模型提交为 0，外层原会话继续。 |
| `sse`、`json` | HTTP 200，内层真实 `/dev/pts` 一次搜索 HTTPS，模型 `claude-opus-5-5`。查询、标题、链接及 `srvtoolu_flower_websearch_pty` 按回执配对，保留模型正文 `Verified search summary.`。实收用量为 11 输入、7 输出、1 次搜索。SSE 的同一外层会话完成 Read 普通工具及下一回复。 |
| `zero`、`zero-json` | `auto` 收到零次的合法回执，HTTP 200，响应只含 `Verified no-search summary.` 文本块，搜索用量为 0。SSE 的外层回执 `searchCount` 为 0，主会话继续。 |
| `allow`、`block`、`max` | 许可域含真实子域。禁止域与相似后缀按完整主机名过滤。最大次数传入原生工具。 |
| `allow-path`、`block-path` | `example.org/blog` 与 `example.org/blog/*` 分别原样进入搜索的允许和禁止规则。核对同域 `/blogger`、转义点段和相似域名的路径边界。 |
| `empty` | 上游返回带原调用 ID 的空数组，并附带一段使用错误文案的模型摘要。公开成功回执保留原调用 ID、空结果数组及独立文本块。 |
| `invalid-domains`、`invalid-max`、`disabled` | HTTP 400 `invalid_web_search`，搜索模型提交为 0。 |
| `foreign`、`revoked` | 异主体账号范围返回 HTTP 503。同一主体的原账号授权撤回返回 HTTP 400 和原账号授权错误。搜索模型提交均为 0。 |
| `overflow`、`missing-receipt`、`incomplete-receipt`、`provider-http-error` | 原模型实收子请求各 1 次。超额、无文本且缺回执、发起调用但缺结果块均返回 HTTP 502。`incomplete-receipt` 的模型正文含同样的错误文案。上游 HTTP 503 原状态正常传达。 |
| `unavailable`、`unavailable-no-request-id` | 均保留结构化错误码和原调用 ID。分别保留上游计量 0 和 1，第二个场景省略上游 `request-id`。外层会话继续。 |
| `cancel` | 外层 Esc 结束在途搜索，内层 PTY 退出。原外层会话完成后续 Read。 |

### 空命中、零次搜索与工具错误复核

监督原版 2.1.293 对照位于 `/tmp/flower-websearch-supervisor-pldq3hyo/{empty,error}/shim.jsonl`。候选 `empty` 与 `unavailable` 使用相同的 `allowed_domains: ["example.org"]`，分别核对外层原生子请求和内层模型实收声明。两条外层工具回执的 `searchCount` 均为 1，`tool_result` 均省略 `is_error`。`unavailable` 在外层 `toolUseResult.results` 为字符串 `Web search error: unavailable`，公开响应保留同次上游结构化错误和原服务器调用 ID。该场景上游计量为 0，公开计量保留 0。

用监督的 `public_bounds.py` 在候选上复现后续反馈，修改前 `path` 为 HTTP 200，`zero` 为 HTTP 502。修改后两者均为 HTTP 200。`path` 保留 `example.org/blog`、来源和模型摘要。`zero` 输出原摘要、零次用量，原终端继续。记录分别位于 `.git/flower-websearch-zero/pre/` 和 `.git/flower-websearch-zero/supervisor/`。

沿用上方的 `run_websearch_pty` 命令，可分别选 `--case zero`、`--case zero-json`、`--case allow-path`、`--case empty`、`--case unavailable`、`--case unavailable-no-request-id` 或 `--case incomplete-receipt`。离线回放工具错误需要同轮原始结构化结果和服务器调用 ID。`zero/shim.jsonl` 的真实回执可直接回放为文本与零次用量。

## 其他回归和差异

```bash
cd /root/project/flower2api-websearch
git diff --check HEAD
git diff --stat HEAD
git diff HEAD
PYTHONPATH=images/account:services/orchestrator:deploy/flower2api \
  python3 -m unittest discover -s images/account -p 'test_tui_*.py'
node --check --input-type=module < images/account/tui-mod/hooks/session.js
node --check images/account/tui-mod/hooks/opening-usage.cjs
node --check deploy/flower2api/fixtures/native_model_send/websearch_pty_observer.cjs
python3 deploy/flower2api/build_tui_kernel.py --source "$PWD" --output .git/flower-websearch-kernel
```

账号侧 277 项回归通过，包含 8 项新增搜索回执回归和 1 项原生搜索终态票据回归。固定版账号内核打包包含 `tui_websearch.py`。`cargo fmt --check` 在候选及基线均退出 1，基线的格式差异见 `.git/flower-websearch-fmt-base.log`。

Rust 全库 770 项通过，16 项按仓库配置跳过，日志为 `.git/flower-websearch-rust-suite-final.log`。定向 `tui_native_drain` 通过 14 项，含同主体、异主体及账号归属歧义断言。将上方 Docker 构建的 Cargo 参数改为 `test --offline --locked --features v3-verification --lib --no-run` 可重新生成测试程序。本次候选测试程序已保存在 `.git/flower-websearch-tests/candidate`。验证镜像提供测试所需的 Python 和 OpenSSL。临时 CA 只挂到验证容器。

```bash
openssl req -x509 -newkey rsa:2048 -nodes -subj '/CN=Flower2API local Rust tests' \
  -days 2 -addext 'basicConstraints=critical,CA:TRUE' -keyout /dev/null \
  -outform DER -out .git/flower-websearch-tests/verification-ca.der
docker run --rm --pull never --network none \
  --mount type=bind,source="$PWD",target=/checkout,readonly \
  --mount type=bind,source="$PWD/.git/flower-websearch-tests",target=/tests,readonly \
  --mount type=bind,source="$PWD/.git/flower-websearch-tests/verification-ca.der",target=/run/v3/verification-ca.der,readonly \
  --workdir /checkout/services/gateway --entrypoint /tests/candidate \
  flower2api-fast-candidate-account:implemented --test-threads 12
```

现有 `ttl-bash` 回归也通过。真实终端执行 Bash 一次并回填原 ID `toolu_stock_bash_cache_fixture`。该脚本同时执行两个普通 API 对照。回归记录在 `.git/flower-websearch-existing-bash.log`。
