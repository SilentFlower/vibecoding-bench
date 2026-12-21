# 实施与验证

## 顺序

1. [x] 从 [已核实的 Claude Code 分层](research/prompt-layers.md) 建立最小合成用例。首轮同时提供自定义顶层、与追加内容合并的默认正文、Skill 列表及 Hook。次轮增加独立 Hook、手动技能正文与真实工具组。先固定三档基线和方案 A 的差异。
2. [x] 检查 `services/gateway/src/model/account.rs`、`store/account_store.rs`、迁移注册表、`handler/router.rs` 和 `service/agy_account.rs`。补齐账号字段、平台校验、数据库迁移和读写。覆盖旧两位全组合、缺省、非法动作、并发差异更新与跨平台隔离。
3. [x] 在 `service/gemini/messages.rs` 记录来源。核对 `gemini.rs`、`gemini/receipts.rs`、`agy_contract.rs` 与 `runtime_transport.rs` 的生成、追问、工具回填及恢复。保持独立投影和有效输入身份一致。验证受控诊断及 V2 原生系统段。按实际跨进程改动同步 V2 监督器、能力和登记信息。
4. [x] 对齐 `apps/web/src/api.ts`、`Accounts.vue`、`RequestDiagnostics.vue` 与合成浏览器夹具。验证新建、编辑重开、仅修改其他字段、V1/V2 待切换和移动端。账号页表明顶层自定义指令也会省略。
5. [x] 用隔离模型接收端核对普通、流式 Messages 和 Gemini。检查工具回执、压缩后续问、停放、断开重试和旧会话，核对输出标记及投递次数。保留后续检查所需的实验记录。
6. [x] 增补同一设置下的三个默认关闭条目。补齐账号差异读写、旧库升级、有效内容筛选和原工具轮选择固定。验证真实客户端主动压缩、AGY 检查点及八种组合的隔离回环，刷新条目清单和四档对照。
7. [x] 对照客户端压缩、重载、再经 AGY 远程压缩的各轮分片。核对检查点越过提醒后仅补一次，覆盖首轮混合 Hook 和工具等待。核对原生 CLI 配置与用户侧扩展的落点。
8. [x] CHK-002、FBK-001 至 FBK-003。验证导入旧工具时的顶层变化、409 后更新项目规则、接手账号开关与原工具不同、保留令牌数变化。核对双库领取、准备撤销、重启重读、并发与工具交付次数。
9. [x] CHK-001、CHK-003。用 SessionStart 和 UserPromptSubmit 示例对照客户端自动段落，验证恢复清单、仅剩扩展的用户轮和末轮只含关闭提醒时的普通及流式响应。

## 验证命令与前提

从仓库根运行以下命令。浏览器使用合成 API。网关 API 测试使用当前构建的调试二进制和临时数据库。

```bash
npm --prefix apps/web run build
(cd services/gateway && cargo fmt --check)
(cd services/gateway && cargo test --locked --lib handler::router && cargo test --locked --lib service::gemini)
(cd services/gateway && cargo test --locked --lib store::database_migrations && cargo test --locked && cargo build --locked --bin claude-code-gateway --bin account-sender)
python3 -B deploy/flower2api/verify_agy_accounts_ui.py
python3 -B deploy/flower2api/verify_agy_accounts_api.py
python3 -B deploy/flower2api/verify_request_detail_design.py
.venv/bin/python -B deploy/flower2api/verify_agy_gemini.py --image "$AGY_ACCOUNT_IMAGE"
.venv/bin/python -B deploy/flower2api/verify_agy_native_loopback.py --image "$AGY_ACCOUNT_IMAGE" --client-extensions
.venv/bin/python -B deploy/flower2api/verify_agy_native_loopback.py --image "$AGY_ACCOUNT_IMAGE" --auto-compact
PYTHONPATH=agy-candidates/tui-1.5.20/services/orchestrator:services/orchestrator .venv/bin/python -B -m unittest test_tui_supervisor_prompt_pin test_tui_checkpoint_resume
PYTHONPATH=services/orchestrator:deploy/flower2api .venv/bin/python -B -m unittest discover -s deploy/flower2api -p 'test_agy_artifact.py'
```

- 数据库验收在全新隔离 PostgreSQL 实例内设置 `CCRB_TEST_POSTGRES_URL` 后，在网关目录运行 `cargo test --locked --lib postgres_native_backend_migration_create_update_and_rollback -- --ignored`。扩充相应数据库用例，覆盖旧库升级及重复迁移、四档写入、局部更新和回读。SQLite 用隔离临时库同步覆盖。
- 指定已核对的本地测试镜像，使用 `.venv/bin/python -B deploy/flower2api/verify_agy_native_loopback.py --image "$AGY_ACCOUNT_IMAGE" --system-reminder` 做旧行为回归。现有 `--system-reminder` 单独运行走 V1。参照同文件第 3639 行的 `native_v2_fixture` 和 `--terminal-text` 路径扩充断网 V2 四档用例，执行时核对 `agy_tui` 绑定、当前候选摘要、实际接收端系统段、逐轮用户输入与工具次数。区分原生实收和合成发送器证据。
- 若修改候选源码，在新的私有临时目录运行 `.venv/bin/python -B deploy/flower2api/agy_artifact.py prepare-registration --directory "$AGY_REGISTRATION_TEST_DIR"`，与 `services/orchestrator/agy_kernel_release.py` 和配套交付清单核对。复验新旧内核兼容。
- V2 四档单独运行 `verify_agy_native_loopback.py --client-extensions`。对照原厂终端实际发送的稳定系统段、用户内容和内核回执。使用经 Ubuntu 索引摘要核验的 GCC 13.3.0-6ubuntu2~24.04.1 编译 V1 配套，确保 V1 摘要保持不变。

## 验收与回退

- [x] A1 账号选四档可回读。新账号默认和旧值稳定。V1、CC 回归和双库校验通过。
- [x] A2 顶层标记实收为零。确认 AGY 原生系统段，Skill 和两种 Hook 在预期用户位置，手动技能和项目规则保持原文。
- [x] A3 翻转同形体开关、历史恢复和长工具链压缩。核对技能名、工具参数及 ID，确认每个工具结果交付一次。
- [x] A4 入口差异与实际诊断相符。缺少新证据的旧记录保持未知。核实只产生脱敏摘要。
- [x] A5 三项初始关闭、分别回显，保留用户原文和项目内的相同内容。回填、检查点和恢复沿用筛选结果。
- 如需回退，仅回退本任务涉及的应用代码及配套登记。保留历史数据和已有工作区改动。

## 本地验证记录

[脱敏统计与压缩轮次](research/verification.json) 包含终端版本、测试口径和各轮计数。

- 默认网关测试在修复前通过 1,083 项，修复后通过 1,087 项，配置跳过 32 项。另在无外网的临时 PostgreSQL 15 中通过账号迁移、旧账号读写及工具回执原子领取 3 项。SQLite 覆盖 28 至 29 迁移和兼容回退标记。
- 前端构建、合成浏览器账号页、请求详情和网关 HTTP 账号接口通过。验证折叠、键盘展开、保存其中一项、切换内核和 390 像素窄屏。
- 原生监督器测试 40 项、配套归档测试 51 项、系统发布测试 17 项通过。使用已核对的编译器重复构建，V1 标识保持一致，V2 标识为 `670a3d2a30f19ab044a4907a53d312189a1874907ab61c8d112676458e3e0912`。两次归档逐字节一致。
- 断网 V2 原厂终端覆盖四档、流式、历史、八种开关组合、压缩后独立提醒和 Gemini 双入口，共 18 个投递用例。串联压缩后另测四轮。真实客户端采样、合成上游与工具边界见 [分层和实收记录](research/prompt-layers.md)。合成发送器覆盖 103 次提交。工具开出后改设置的回填与重读记录为一次交付。
- 新增独立历史和异常后追问用例，直接在临时 SQLite 上覆盖首次与跨会话导入、并发重读及四种令牌开关变化。额外在临时 PostgreSQL 15 复跑相同的 22 次派发。该 HTTP 夹具预建的 `api_tokens` 两个时间字段使用文本，规避现有时间字段鉴权错误。回执使用项目原始建表和索引，三个 Rust PostgreSQL 测试使用各自全新的原生测试库。
- 通过占用唯一数据库连接确定性验证成功回执先于响应终态。另在真实网关持有 SQLite 写锁，释放后首问返回 200，回执为 `success`。重启和切号测试使用独立服务实例与同一数据库，核对原工具归属及首次独立追问的开关。
- `git diff --check` 通过。网关全量 `cargo fmt --check` 仍提示既有差异。基准有 486 个格式差异块，当前有 484 个，逐项比对新增和修改行的差异为零。新迁移源单独通过 rustfmt。
- 最终构建复跑 `--tool-history-timeout-recovery`。首输出超时后同一会话继续工作，旧工具重放 0 次，备用账号交付成功。两次长流分别静默 251 秒和 252 秒，均收到 9 次保活注释和 4 次 ping。模拟连接提前关闭时本地测试服务记录一次写入断开。回环验收脚本正常退出。
