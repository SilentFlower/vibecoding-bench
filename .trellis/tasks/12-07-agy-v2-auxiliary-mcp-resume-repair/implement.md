# 实施与验证

1. 冻结独立检出基线 `31683ea42` 与旧推送计划的六个文件的改动。原推送确认由本次消息取消。核对 `gateway.rs` 与 `gemini.rs` 的真实入口和 `RequestSession` 用法。
2. 修改 AGY Messages 的固定 title、旧文本 title 和 suggestion 识别、设置拦截与作用域处理。补有 billing 与 schema 的原版样本、两块系统提示的转发形态及最相近的反例，验证不同小版本、无 billing 的建议及普通请求回落。
3. 调整 V2 `tool_schema.py` 和 `tui_caller_tools.py`。覆盖 47、48、48 到 64 内的实际长名称、大于 64、哈希别名碰撞及还原原名的测试。
4. 接通 `interactive.py` 与 `tui_supervisor.py` 的冻结能力记录、同会话历史恢复和临时工作区。测试已有工具热续、无工具转有工具、旧检查点、历史失配、同会话并发及提交前失败恢复。保留已通过的 `manage_task` 回读验证，覆盖旧纯文本检查点续轮、写锁、晚落盘及执行 ID 失配。通过原厂回环采集只读内置工具和业务错误的最小回执字段，覆盖中间文字到最终正文的流式过渡。
5. 扩展 `diagnostics/agy.rs` 与实际原生失败转发表的受控标记。检查保留已有 provider 分类、禁止保存上游错误正文及未经核对的事件。补实际失败事件的存储断言。
6. 复用 `stage` 和 `prepare-registration` 从已改源码生成候选与归档的实际摘要，更新 `agy_kernel_release.py` 与 `SYSTEM-UPDATES.md` 的精确身份。完成适用规范和 Check-All。

## 回归入口

- 从 `services/gateway` 执行 `cargo test --locked --lib service::gateway`、`cargo test --locked --lib service::diagnostics::agy`、`cargo test --locked --lib service::gemini`。记录实际成功命令和数量。
- `python3 -B -m unittest discover -s deploy/flower2api -p 'test_agy*.py'`，并用项目环境跑 `test_agy_kernel_selection.py`。登记包构建使用 `python3 -B deploy/flower2api/agy_artifact.py prepare-registration --directory <验证目录>`。
- 使用现有 `deploy/flower2api/verify_agy_native_loopback.py` 的隔离入口以及实际 V2 sender 探针补整轮测试。合成标题与原档案的固定标题块匹配 SHA-256。断网环境验证关闭拦截时同一公开 ID 的辅助轮与主轮独立。验证六十多工具中的长短名、冷导入后的实际工具发现、当前轮模型提交次数、原 ID 回填和可见 SSE 结束。官方 CLI 观察前缀拼接、`--resume` 的能力与工具可见范围，独立记录替身和实际 CLI 的覆盖。
- 固定标题测试使用独立检出运行目录里的 `.trellis/.runtime/agy-v2-auxiliary-mcp-resume-title-fixture.json` 中按固定 SHA-256 核对的固定系统提示词。测试只构造合成用户内容和合成会话。
- `git diff --check` 与准确文件集合复核。确认本轮回退保持原检出中的基线六文件和已登记旧内核的身份。

## 回归记录

| 验收 | 实测结果 |
| --- | --- |
| A1 标题与建议 | 断网回环使用实际 Rust 网关和发送器、固定标题 SHA 及合成原生执行端。本地标题发出零次模型请求。关闭设置后主轮等待期间，标题与建议均独立收口。修改标题摘要的反例进入普通生成。Rust 单测核对两个系统块、不同小版本的 billing、原结构化格式和相近反例。 |
| A2 名称与回填 | 原厂 1.5.20 在新会话登记 65 个声明。47、48、54、64、65 字符的样本拼接前缀后符合原厂长度限制。单测使用实际 MCP stdio 进程，核对别名碰撞、参数包装及原名称和 ID 的一次回填。 |
| A3 能力迁移 | 实际 Rust 网关、发送器和原厂 CLI 在同一公开会话从缺少 `inherit_mcp` 的旧检查点创建新原生会话。新会话写入 `inherit_mcp=true`，模型请求包含调用方更正过的历史。回环的合成上游只收到原厂内置工具声明，真实账号的模型选用客户端工具及原 ID 回填待验证。合成执行端的实际 HTTP 入口已完成一次原 ID 回填。 |
| A4 内置回读 | 固定原厂 CLI 写出 `step_type=132` 的终态 3、4、7。三种工具返回后均保持进度正文、后续流式正文及最终尾段。单测覆盖纯文本多轮、SQLite 写锁、执行延迟、未知状态和错调用身份。 |
| A5 请求诊断 | 实际 HTTP 回环的控制错误返回 503，尝试详情同时保留 `error_type` 和 `control_error_code`。Rust 存储测试覆盖归属失配、未知错误和供应商分类优先级。 |

- Rust 网关库测试通过 813 项，18 项标记忽略。新增的标题与建议形态测试通过。网关和发送器编译及前端构建通过。
- AGY 部署侧单测通过 45 项。候选登记与选择通过 12 项，其中归档异常注入单独运行。
- `prepare-registration` 产生与独立构包逐字节一致的 287425 字节归档。归档 SHA-256 为 `5eb3fc50b95b06abdf724339487d30992cd161897e3aa8f3c429817fb0608de0`，V2 摘要为 `fb29bff4a193a0420cdeeab04e2c5257f9a0e78f152b16a21d04e242d10dcf6a`。
- Check-All 为全面检查。补齐 A3 需要使用已授权的原厂测试账号执行无工具首轮、带工具续轮及原 ID 回填，核对模型实际获得声明和完整回执。当前结果保持部分验证。

## Review 修订回归

- 原厂 1.5.20 的 SQLite 轨迹在两个方向上保留创会继承标记。改写启动文件后 `--resume`，原标记 0 或 1 均保持。实际 HTTP 至 CLI 回环验证缺字段的无工具会话新建工作区并登记 65 个工具。缺字段且已启用工具的续轮保留原 UUID 和工作区，CLI 复用原生档案。
- 部署单测验证旧历史读回失败、只有原生坐标、旧候选缺少导入能力及声明范围禁读页时原检查点保持原字节。模式切换后的提交超时会保存同源配置，新的追问完成，原未决问题继续受防重保护。
- 真实 SQLite 写锁持续 200 毫秒后回读成功。终步空串和空值均由已核验的非空正文收口。原厂成功、参数校验错误及执行错误的流式回环复跑通过。
- 实际 HTTP 回环使用原摘要的客户端建议和合成执行端。非流式建议启用拦截时零生成。关闭时建议独立执行。账号剥离系统块时两个旧标题模板仍关闭进度提示，普通请求的进度提醒仍有效。同一环境的标题隔离、原 ID 单次回填及控制 503 诊断回归通过。
- AGY 部署单测 46 项通过。候选登记与选择 12 项通过，异常归档诊断单独运行。登记归档为 288804 字节，SHA-256 为 `a649b092df2b2a51cf0558b3b91cb00bfa8666e49179c321ae8b03c044bf9f9c`，V2 摘要为 `5b895950a0225fc4c37dc5ec031990f0cf6ad1763f08d0d0c8f3f527e1ae79ec`。
- `cargo test --locked --offline` 通过 922 项，其中网关库 814 项，仓库标记忽略的测试共 24 项。正式网关与发送器二进制编译通过。`git diff --check` 通过。整仓 rustfmt 检查报告既有格式差异。
