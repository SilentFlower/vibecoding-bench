# AGY 1.6.1 零缓存丢失兼容 Claude Code 2.1.354 ToolSearch 与辅助链路修复

## 前置依赖
- 在 `12-22-agy-1520-retire-phase1-oauth-161` 完成后，基于收口后的唯一 `1.6.1-v2` 登记包实施，并进入 `ftl-design` 详设与写前只读红队。

## 目标
- 解决 Claude Code `2.1.354` 默认常开 `ToolSearch`（`ENABLE_TOOL_SEARCH` 缺省 `"tst"` 且移除非第一方域名门控）请求 AGY V2 `1.6.1` 时每次解锁工具触发 `gemini_pending_results_mismatch` → `history_fork` 冷重建与 100% Prompt Cache 清零的问题，并一并修复实测暴露的其余 4 项 `2.1.354` 独立兼容缺陷。

## 范围边界
- **本轮做**：
  1. **零缓存丢失版路线 B（P0-1）**：
     - 永久冻结 Turn 0 `tools/list`（不发送 `notifications/tools/list_changed`），避免跨用户轮次刷新 `<mcp_servers>` 打碎缓存；
     - 将 `DeferredToolPlaceholder` 设为 Lazy（`eager: false`），自 Turn 0 激活 `call_mcp_tool` / `read_resource` 且不占用 Eager 预算，并配合 `permissions.allow: ["mcp(flowercaller/*)"]`（同时维持内置工具全 `deny` 与白名单 fail-closed 路由）；
     - 仅在工具集单调增量（旧工具集 ⊆ 新工具集且旧 Schema 未变）时允许 `finish_tools` / `_follow_tool` / `parked_tool` / `_resume_checkpoint` / `idle` 复用热续轮并热增 `CallerTools` 白名单，删除或修改旧工具仍安全回退 `history_fork`；
     - `ToolSearch` 回包中的 `tool_reference` 自动展开为完整 Schema + `call_mcp_tool` 调用指引（超 10KB 走既有 `plan_steer` 无损送达），并支持 `read_resource(Uri="schema://<name>")` 按需回读。
  2. **补齐 `2.1.354` 辅助请求模板（P1-3）**：在 `tui_supervisor.py` 补齐 `2.1.354` 的 away summary、suggestion、suggestion probability、title（含自定义语言尾行）识别模板，恢复关掉网关本地 mock 后的 `shadow_fork` 缓存复用并防主会话 409。
  3. **修复短格式模型身份行过滤（P1-4）**：修复 `services/gateway/src/service/gemini/messages.rs` `model_identity_line()` 漏滤短格式 `You are powered by the model <id>.`。
  4. **优化内置工具 Eager 分类（P2-5）**：更新 `CORE_EAGER_TOOLS` 覆盖 `2.1.354` 核心内置工具并将 `DeferredToolPlaceholder` 固定归入 Lazy，避免撑爆 `1.6.1` 19,000 Eager 预算。
  5. **归一化 `/v1/messages/count_tokens/` 尾斜杠（P2-6）**：修复 `gateway.rs` 与 `router.rs` 尾斜杠请求误返 503。
- **本轮明确不做**：不违背 `service-agy-prompt-position.md` 在 `ignore` 档位放行客户端系统文本（客户端延迟工具清单继续通过第四档「保留客户端扩展上下文」承载）；不改动 `platform-release.json` 或触发发版。

## 验收标准
1. 真机/离线容器对真实 `agy-1.6.1` 跑通 Turn 1 `ToolSearch` 解锁未列出工具 → `call_mcp_tool` 调用 → Turn 2 新用户消息续调的全链路：不触发 `gemini_pending_results_mismatch` / `history_fork`，全程 `systemInstruction` 与 `tools` 前缀摘要一致（0% 缓存丢失），且非单调变更（删/改旧工具）与未授权工具名均 fail-closed 拦截。
2. `2.1.354` 离席摘要与两类建议请求在关闭网关本地 mock 时命中 `shadow_fork` 复现主会话前缀缓存，自定义语言标题请求沿独立临时工作区隔离执行且不触发主会话 409；短格式模型身份行在 `agy_keep_model_identity=0` 下被精确过滤；`/v1/messages/count_tokens/` 返回正常计数结果。
3. 重建单 `1.6.1-v2` 登记包两次确定性一致，Python/Rust 受影响单测与写后只读红队全部通过。
