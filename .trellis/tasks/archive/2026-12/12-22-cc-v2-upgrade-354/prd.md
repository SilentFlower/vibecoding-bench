# CC V2 (tui_v2) 升级 Claude Code 2.1.354 并脱离 BUN_OPTIONS preload

## Goal

让 CC V2（`tui_v2`）内核完整支持运行官方 Claude Code `2.1.354`（`BUNAOT01` 纯 AOT 二进制），彻底脱离 `BUN_OPTIONS --preload`（`opening-usage.cjs` / `startup-https.cjs`），保留原厂端到端 TLS 指纹与现有 `2.1.293` / `2.1.321` 平滑共存，支持在账号粒度灰度切换至 `2.1.354` 并满足 2027-01-05 起 `/v1/messages/` 尾斜杠模型路径约定。

## Scope

- **账号 V2 运行时与原生钩子（`images/account/`）**：
  - `2.1.354` 启动时不注入 `BUN_OPTIONS --preload`；保留 `LD_PRELOAD=tui-connect.so` + `tui-guard` 进程隔离（补充 `2.1.354` 必需的只读 Landlock 路径）。
  - 启动期 3 个官方 GET（`policy_limits` / `oauth/profile` / `settings`）改由 `tui_direct.py` 的有界启动期 `CONNECT` 窗口承接，并在启动完成前收回全部启动隧道。
  - 400 模型错误与 thinking 签名修复改由 `session.js`（`session.append` + `turn.step` 终态）与 `tui_direct.py` 延迟交接闭环，不回显未脱敏原文。
  - `engine.js` 与 `tui_direct.py` 兼容 `/v1/messages/` 与 `/v1/messages/?beta=true` 尾斜杠路径。
  - 适配 `2.1.354` 原生 `TurnUsage` 5m/1h 缓存分档、零块 `refusal` 策略封禁落盘、无 preload 的原生 `WebSearch` 正常回执以及断流工具重入识别。
- **编排、网关、数据库迁移与前端（`services/orchestrator/`、`services/gateway/`、`apps/web/`）**：
  - 登记 `2.1.354` 官方二进制 SHA-256，支持 `2.1.293` / `2.1.321` / `2.1.354` 并存与按需预装。
  - 通过只追加兼容迁移（#32）支持持久化账号级 `2.1.354` 版本选择，不触动冻结迁移 #19、不重建 `accounts` 表。
  - 网关私有预留协议做滚动升级 fail-closed 能力协商；前端账号编辑页提供 `2.1.354` 选项。

## Non-Goals

- 不在本轮退役 CC V1（`native293`），留作第三步推进。
- 不引入本地 TLS MITM 代理或自定义 CA 截包（坚持原厂直连 TLS）。
- 不强行将既有 `2.1.293` / `2.1.321` 账号自动迁到 `2.1.354`（保持默认 `2.1.293`，支持逐账号灰度切 `2.1.354`）。

## Acceptance Criteria

1. 离线回环实测真实 `2.1.354` 二进制（无 `BUN_OPTIONS`）：启动期 `CONNECT` 正常放行且启动完成后立刻拒绝非授权 `CONNECT`；流式文本、thinking 签名、工具调用续轮、5m/1h 缓存分档用量、quota 响应头均正确交付。
2. 离线回环实测 `2.1.354` 异常路径：400 thinking 签名错触发历史修复重试、400 政策/超长错返回脱敏 400、429/401 快失败不重试、200 SSE 零块 `refusal` 触发策略封禁证据、中途断流工具快速终止且不泄露二次重试请求。
3. 离线回环实测 `2.1.354` `/v1/messages/` 与 `/v1/messages/?beta=true` 尾斜杠模型请求通过 `engine.js` 与 `tui_direct.py` 校验，非模型子路径仍被拒绝。
4. 离线回环实测 `2.1.354` 独立 `WebSearch` 成功/零搜索路径返回规范块与真实 `srvtoolu_*` ID，错误缺 ID 时 fail-closed 返回 502。
5. 数据库迁移 #32（SQLite + PG 语句路径）通过迁移校验与回滚兼容测试；`2.1.293` / `2.1.321` 既有单测与新增强化单测全绿；`cargo test`、`pytest`、前端类型检查全过。
