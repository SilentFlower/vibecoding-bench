# 实施与验证计划

1. 在 `services/gateway/src/service/gemini.rs` 旁现有回环测试中补全失败样例。从 Messages 转换核对用户追问、实际认领和 `drive` 提交，不用直接赋予发送权替代准入测试。先看到带图失败与纯文字成功。复用合成账号、SQLite 和本地回环，禁止真实模型请求。
2. 核对 `gemini/messages.rs`、`gemini/replay.rs`、`gemini/receipts.rs` 和监督器的读取约定。在首个过窄判断处支持图文和纯图。保持旧文本、工具与断流提示分支。沿用候选内核和现行协议。
3. 验证完整历史、末轮多个文字与图片、纯图、空白加图片、同文换图、相同请求并发、流式与非流式、跨主体回执隔离。覆盖已有工具闭环和尾轮真实回填附图、已开始发送、冷恢复再次拒绝、正常不分叉、会话缺失、工具目录更新。核对下游结果、实际生成次数、图片数和后续追问。
4. 从 `services/gateway` 执行 `cargo test --locked --lib service::gemini`、`cargo test --locked`、`cargo fmt --check`。格式对照以修改前结果为基线，保持未涉及的差异原样。从仓库根运行 `git diff --check` 和 `PYTHONPATH=agy-candidates/tui-1.5.20/services/orchestrator:services/orchestrator:deploy/flower2api .venv/bin/python -B -m unittest test_tui_checkpoint_resume test_tui_supervisor_prompt_pin`。用真实监督器和合成 CLI 验证同一会话提醒变化后的投递与图片。
5. 复核侵入范围和防重，更新普通续问恢复合同。按精确 Git 范围、来源与签名检查发布并交接，线上回归以用户完成升级后可观测的首次图文续问为准。

## 补充回环验证

在 `deploy/flower2api/verify_agy_native_loopback.py` 已有 `--terminal-text` 断网场景保留原生出站验证。以合成模型目录声明图片能力，在同一公开会话变更系统提醒，核对当前图片、旧上下文、回复重读与后续追问。对照真实终端首轮与冷恢复，使用本机已安装的隔离镜像和本批编译的网关、发送器。额外核对构建侧单测和数据库定义。

## 本批发行核对

核对上一版时，指引中的 GitHub Contents 原始输出令 64 字节的二进制签名变为 109 字节。按现行 `system_update_contract.fetch_repository_file` 的固定提交、Git 对象和摘要约定更正 `.agents/skills/flower-loop/references/release.md` 中对应下载示例。以 `v1.60.24` 的真实公开材料验证示例。只修正本次发布要用的取数方式，既有签名和升级协议保持原样。

## 验证记录

- 以 `4d192abbe` 为基线，新增的 Rust 断言首先在原有纯图判断处失败。分别构建基线与当前网关及发送器，对照运行相同的 `verify_agy_native_loopback.py --terminal-text`。基线在系统提醒变化后返回 409。修改后原版终端实收到两张相同字节、顺序不变的 PNG，保留原问题并采用新系统提醒。普通回复与 SSE 重读一致，末帧只出现一次，原会话下一问成功。
- 断网回环使用本机账号镜像、固定 AGY 1.5.20、合成账号和本地 TLS 上游。实测纯图、图文、多图和无搜索声明场景。额外按 AstrBot 显式头回放 111 条合成前文、52 个工具、系统词增加 52 字节及工具声明重排。首次尝试为同一提醒失配短码，后续分叉生成一次，另四次重发复用回复，下一问正常。线上实际用户数据和离线合成样本分开归因。
- 以回环上游阻塞首个生成，确认并发普通与流式请求绑定同一回执。两次请求只生成一次。同文换图独立生成，第二主体独立生成。合成调用方工具边界中，前轮 Read 只交付一次。另一个回填与图片同轮的场景沿原工具历史导入，原结果及图片各出现一次，后续可继续追问。跨进程重启或旧响应回收后沿原有后继认领规则处理。
- 网关 `cargo test --locked --lib service::gemini` 通过 86 项。全量 `cargo test --locked --no-fail-fast` 通过 1063 项，默认忽略 31 项。其中 12 项 PostgreSQL 测试在断网的独立临时库补跑通过。剩余 19 项属于独立夹具。两组 AGY 监督器测试通过 19 项。部署侧使用与冻结登记包一致的 GCC 13.3.0-6ubuntu2~24.04.1，按模块隔离运行 35 组共 451 项通过。数据库定义核对通过。
- `cargo fmt --check` 在基线和当前版本均返回 1。忽略输出中的位置行号后，两份输出逐字相同，共 44 个文件、484 个格式差异段。`git diff --check` 通过。
- 用修正后的发布指引核验 `updates/v3-migrations` 的目录提交 `38a6662e8a4ba41db486387dfd4636b102469c07`、发行 `system-ci-49066449393-1` 对应的 `v1.60.24` 和源码 `fa2003e91`。真实目录、发行清单及小附件验签与摘要核对通过。GitHub 返回的大包大小及声明摘要与签名预期相符。
