# 实施与验证

1. 隔离检出 `dff27c166` 对应的发布分支。载入网关工具续轮和编排 V2 兼容合同，定向固化四种失败输入。基线的工程任务材料以本任务目录为准。
2. 修改 `gemini/messages.rs`、`gemini/websearch.rs` 及对应网关入口，将独立搜索判定和普通续问目录投影对齐。验证同请求的真实工具声明、回填和独立搜索。
3. 修改 `gemini.rs` 中的原轮优先、独立历史准入及重读。检查 `gemini/receipts.rs` 和 `gemini/replay.rs` 的条件认领。让追加工具或合法输入变化的追问使用独立生成。验证旧记录、同文重读、正向工具结果和异常归属。
4. 接通普通文本新问题的独立准入。核对 `agy_runtime.rs`、`runtime_transport.rs` 及 AGY V2 的 `tui_supervisor.py`、`tui_rejections.py` 现有能力和受信信封。加入原作业占用、两个不同问题、在途重发、超时原样重发和容量满额的用例。
5. 为具备独立许可的请求接入获准账号回退。验证 `agy_account.rs` 和 `gemini.rs` 的候选范围、原回执账号、预留归还、竞态和最终派发归属。发送开始和提交未知用例验证已有回执保护。
6. 在 `services/gateway` 运行 `cargo fmt --check`、定向测试及 `cargo test --locked`。用 `deploy/flower2api/test_agy_artifact.py` 核对候选与发送器。复用 `verify_agy_native_loopback.py` 执行四项合成回放，并复跑已有 `--messages-search`、`--text-timeout-recovery`、`--tool-history-timeout-recovery`。以实际采集的模型调用、回执状态和工具事件核对验收。
7. 复核候选、账号镜像与控制网关是否需要配套更新。使用 Trellis Check-All 汇总 A1–A5 的验证证据后进入项目交付流程。

## 验证记录

- 业务变更位于同分支隔离检出 `/root/project/flower2api-agy-history-recovery`，基线 `dff27c166`。网关与发送器均从本次源码构建。
- `verify_agy_native_loopback.py --tool-history-timeout-recovery` 成功。原工具冷回填 120 秒返回 503。并发续轮只有一次主派发，旧工具执行次数为零。新增工具声明、后续 Read 和同窗口再次追问均返回结果。双名额纯文本执行中，同文重读合计一次主派发。满额的另一笔请求等到名额释放。普通 WebSearch 声明引起的搜索次数为零。
- 同一回环用真实账号停接接口和运行时准备故障分别触发两次换号。两笔新主调用均在获准备用账号完成。备用账号新工具仅收到一次结果。关闭备用账号授权时新增模型派发为零。
- `verify_agy_native_loopback.py --text-timeout-recovery` 成功。原样重发 409，原窗口的新消息和后续问题返回正文。`--messages-search` 成功，四笔独立搜索、来源过滤、热工具回填和取消均通过。
- `cargo test --locked` 在实现验证期间通过 822 项库测试及 108 项集成测试，24 项按套件标记跳过。最终行为改动重跑 `cargo test --locked --lib 'gemini::'`，通过 38 项，1 项按套件标记跳过。全库格式检查的历史差异已与基线比对，本次新增格式差异为零。`git diff --check` 通过。
- `test_agy_artifact` 26 项通过，重建归档为 295209 字节，SHA-256 为 `403f0b2ac3baa6e32b535231163ee37bd4cba7028f9f8c0ef3e239db7e0c3ab1`。V2 登记摘要为 `50c416f78586f5fb5ac5b0851b5b81cc505400e72d5f86eb02df5f875b7e71b9`。
- [上线后验证] 发布方按配套发行安装网关和 V2 候选后，使用原 Claude Code 窗口发一条新问题，继续完成一个新工具回填。预期原窗口收到回复，新工具单次送达，原轮的派发记录保持原归属。
