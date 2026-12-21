# 实施与验证

1. 记录现有 [回填修复](../12-07-agy-v2-tool-continuation-repair/implement.md) 的实现基线。在独立检出复现合成 409，保留现有工作的差异边界。当前已通过运行时的失败会话冷恢复基线用例。用同会话新增「继续」补测 `active` 待核对，以及旧未决记录文字相同两种情形。
2. 在 Messages 入口核对追加输入和旧工具完整归属。复用独立追问回执推进提交，核对新请求失败、发送边界、并发重读和原轮消耗状态。确认固定断流提示、失配和回执不足走原保护。
3. 在现有私有发送链和 V2 候选上核验恢复输入，按实际工作区归属执行冷导入。模拟旧进程丢失、持久状态未更新、重启和迟到事件，核对模型实收历史和同一会话后续回填。在混合版本环境核对当前的可用能力和错误投影。
4. 在 `services/gateway` 运行 `cargo test --locked --lib service::gemini` 和 `cargo fmt --check`。在仓库根运行 `PYTHONPATH=deploy/flower2api:services/orchestrator python3 -B -m unittest test_agy_artifact.AgyRegistrationTests.test_tui_releases_failed_session_and_keeps_submitted_prompt_guard`，按同一夹具补测恢复、原轮防重和下一次回填。
5. 复用 `deploy/flower2api/verify_agy_gemini.py` 的真实 HTTP 网关和合成发送边界，增加 V2 的 409 与同会话继续序列。配对验证同批发送器与真实候选监督器的私有输入及模型派发。参照 `deploy/flower2api/verify_agy_native_loopback.py` 的断网和制品一致性验证，按实际支持的 V2 入口运行，输出原轮和新轮分别收到的模型请求计数及后续工具响应。上述验证使用合成数据和回环模型。
