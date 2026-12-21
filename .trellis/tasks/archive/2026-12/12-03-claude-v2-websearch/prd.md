# Flower2API Claude V2 支持交互式 WebSearch

## Goal

让原版 Claude Code 2.1.293 经 Flower2API Claude V2 的公开 Messages 入口运行内置 WebSearch，读取有真实工具回执的搜索结果并正常继续会话。

## Background

- 开发基线为远端 `flower2api` 的 `7f7c5966418fe594c7db23698802ae6a34b7bd7f`，发行描述为 `v1.51.0`。普通 Git clone 的独立检出为 `/root/project/flower2api-websearch`，分支为 `feat/claude-v2-websearch`。
- 现场原版 2.1.293 提交独立的 `web_search_20250305` 声明。V2 在投递前给出 `direct_input_unsupported`，截图对应 `53d276f8c`。现场也观察到仅放行入口时，直发回包的 `serverTools` 从 0 到 1 会触发 502。基线中的对应检查见 `images/account/tui_cold_history.py:438`、`images/account/tui_direct.py:850`。
- 固定 Magpie 源码 `/tmp/flower-websearch-magpie.fe1kiLi6` 位于 `da8ccee2d9db58fd28c292dfaaa57c8446c7eaa1`。监督回执与回放材料在 `/tmp/magpie-tui-search-proof.VJQ4rTuQ`，用于对照交互路径、查询、来源标题和链接及 JSON、SSE 形态。

## Requirements

- R1。支持 V2 的独立 `web_search_20250305` 请求。本轮按需启用内层原版交互 CLI 的 WebSearch，并从真实回执构造 Messages 响应。保留请求的模型和响应格式、真实来源及同轮模型文本。合法的 `auto` 零次搜索以文本和零次用量结束。
- R2。搜索子请求沿原用户、账号、模型和网络授权运行。已有主会话归属时使用原账号。搜索的内部状态和回执与原会话普通工具账本隔离。普通工具继续由原有授权方执行。
- R3。查询、允许或禁止的域名及最大次数按声明执行。无效声明、身份或归属冲突在对应执行前拒绝。真实的工具失败、模型失败、缺失或错绑回执按各自失败路径传达给调用方。
- R4。提供独立工作区内的实现与差异说明，记录可复跑的验证命令及版本、进程、账号和调用证据。公开入口验收由真实交互 PTY 发起，模型提供方采用隔离回环夹具。

## Acceptance Criteria

- [x] 原版 2.1.293 外层 PTY 触发公开 V2 请求。内层原版 PTY 的查询、标题、链接和同轮模型文本与实际响应一致。公开 JSON 和 SSE 的调用块与结果块按 ID 配对。`auto` 零次回执保留本轮真实文本和零次用量。（R1）
- [x] 在相同会话完成搜索、客户端普通工具回填与后续提问。核对外层普通工具 ID、内外 PTY 归属，以及内层搜索的账号和实际出站模型。错误主体、模型或失效授权沿既有门禁返回，拒绝样本在模型端无对应搜索提交。（R2）
- [x] 覆盖允许域、禁止域、域名与路径边界、非法或冲突域规则、有效及非法次数、超额和禁用调用。核对正常空结果与真实失败的响应，包括上游省略 `request-id` 的实际工具错误。失败、取消和未知状态后的原会话仍按现有规则处理。（R3）
- [x] 交付精确任务路径、工作区、基线、实际执行的命令、通过项和待核项，便于监督窗口独立复查。（R4）

## Out of Scope

- 发布、部署和生产模型调用另行安排。
