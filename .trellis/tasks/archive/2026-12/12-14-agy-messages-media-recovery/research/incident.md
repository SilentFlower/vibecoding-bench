# 脱敏证据与复现

## 线上

- 运行基线为 `v1.60.24`。12 月 14 日 11:51:39 至 11:51:58（北京时间），同一显式 AstrBot 会话的五个外部请求各一次尝试，均为普通 Messages，工具数 52。网关记录 `agy_tui_system_reminder_history_mismatch`、`unsent_rejection=true`、`history_fork=false`。五次均止于本地预检。末笔为 `53aba45f`。
- 同一会话上次完成于 12 月 13 日 22:40。旧会话检查点已有提醒摘要，状态为 `ready`。新旧请求前 111 条对话去重标识一致，增加一条助手回复和一条用户追问。系统段增加 52 字节，工具声明长度相同、标识不同。五次失败之间的请求序列指纹相同。
- 入口 `gemini/websearch.rs:39–47` 仅在唯一专用搜索声明下解析独立查询。另一个会话 `60fff4bc` 的 `web_search_anysearch` 调用出了原生元数据错误，需分开归因。
- 线上末轮文字与图片组成、具体变化的提示字段仍待核实。拒绝日志中的分叉位是当次尝试状态，需再看后继尝试。已核实五笔各只有一次尝试。另一个可能保留原拒绝码的路径是 `gemini.rs:14470–14505` 的失效快照更新失败。该样本缺少这一分支的直接证据。

## 隔离验证

临时网关副本以仓库的 `tui_gemini_historical_tool_followup_recovers_via_history_fork` 搭建合成 sender，使用 `messages::convert_request`、`ToolBatch::read`、`messages_history_followup`、`begin_history`、`drive` 和内存 SQLite。前文是完成工具调用、收到结果、助手已作答，末轮替换为文字、文本加图片或纯图。使用 52 个合成工具和有无普通搜索工具的对照。

| 预检差异 | 现有路径 | 分叉发送次数 |
|---|---|---:|
| 文字续问 | 200 | 1 |
| 图文或纯图 | 409 | 0 |
| 图文去除搜索声明 | 409 | 0 |
| 对照组通过现有历史认领取得发送权，带图提交 | 200 | 1 |
| 已有写入进度后再报失配 | 409 | 0 |

用实际候选 `TuiSupervisor`、冻结的提示词规则和 `test_tui_checkpoint_resume.py` 的 `FixtureActor` 交叉验证。提醒不变时四类输入均能热续。只改变系统段时四类均在发给 CLI 前产生同一短码。向独立历史发送完整输入时均成功，每图片交付一次，原会话下一问均成功。候选测试 19 项通过。临时网关用例与其相关回归共 9 项通过。

## 基线

在 `4d192abbe` 执行 `cd services/gateway && cargo fmt --check` 返回 1，涉及 44 个已有文件，`gemini.rs` 含 77 个格式差异位置。保留原差异，只对比本批相关片段。
