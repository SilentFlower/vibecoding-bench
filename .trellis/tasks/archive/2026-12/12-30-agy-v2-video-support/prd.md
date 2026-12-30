# AGY V2 原生视频支持（Gemini 与 Messages 双入口）

## Goal

打通 AGY V2（`agy-1.6.1` 交互内核）在 Gemini（`/v1beta/models/:action`）与 Anthropic Messages（`/v1/messages`）双入口下的原生视频附件透传能力，覆盖原厂 `agy-1.6.1` TUI 实测支持的全部 4 种视频格式（`video/mp4`、`video/webm`、`video/quicktime`、`video/x-msvideo`），放宽 Gemini 正文上限至 `64 MiB`，并在 V2 粘贴阶段实时识别原厂超限提示转为 HTTP 400。

## Scope & Non-Goals

- **纳入**：
  - 支持 `video/mp4`、`video/webm`、`video/quicktime`（`.mov`）、`video/x-msvideo`（`.avi`）在 Gemini 入口（`inlineData`/`inline_data` 及冷历史/工具附件）与 Messages 入口（用户消息与 `tool_result` 的 base64 `image`/`video`/`document` 块，按 `media_type` 统一判定、不按块大类强卡）的端到端原样透传；视频内容仅校验非空有效 Base64，不做容器魔数拒绝；
  - 编排目录解析 `decode_media_support` 补齐 4 种视频 MIME 采集，并按原厂 `modelcatalog.matchSupportedMime` 规则支持 `type/*` / `*/*` 通配符（显式精确键优先，不合成未声明键）；
  - Gemini 入口正文上限 `BODY_LIMIT` 从 `16 MiB` 放宽至 `64 MiB`；入口不硬编码单文件体积上限，改为在 V2 `attach_images()` 实时识别原厂 `agy-1.6.1` 编辑框 `couldn't attach <file>: media too large:` 并秒级映射为 HTTP 400 `AGY_MEDIA_TOO_LARGE`，贯通 Gemini 与 Messages 公开错误码及精确嵌套字段路径；
  - `/v1/messages/count_tokens` 补齐 `type: "video"` 有界估算；重建确定性 `1.6.1-v2` 登记包与配套测试。
- **不做**：
  - 不新增数据库表、账号配置开关、Docker 镜像依赖或旧内核视频协议能力门禁；
  - 不加视频容器魔数校验、入口单文件体积硬拦截与 Messages 块大类强校验；
  - 不放开原厂 TUI 粘贴无效的音频（`audio/*`）、其他视频容器（`.mkv`/`.flv`/`.wmv`/`.3gp`/`.mpeg`）与 `image/svg+xml`；不支持自定义 `videoMetadata` 透传与用户消息 `url`/`file` 外链来源。

## Acceptance Criteria

1. 离线真实 `agy-1.6.1` 回环中，Gemini 与 Messages 双入口提交 `video/mp4`、`video/webm`、`video/quicktime`、`video/x-msvideo`（含纯视频无文本、冷历史导入、Messages `tool_result` 热 steer 挂视频）均可原样透传（上游 `inlineData` 逐字节 SHA-256 一致），且 `transcript_full.jsonl` 的 `USER_INPUT.media` 校验通过。
2. 当原厂 `agy-1.6.1` 在粘贴阶段报告 `couldn't attach <file>: media too large:` 时，V2 秒级关闭脏终端并无损返回 400 `AGY_MEDIA_TOO_LARGE`（Gemini 与 Messages 均携带结构化错误码与精确嵌套字段路径，无 12s 停滞 502）。
3. 模型目录缺失观测值时返回 503、显式 `false` 返回 400 `AGY_MEDIA_UNSUPPORTED`，绝不放行至 `agy-1.6.1` 被静默丢弃；目录支持 `video/*` / `*/*` 通配且精确 `false` 优先。
4. `/v1/messages/count_tokens` 对 `type: "video"` 与 `document(video/*)` 采用有界估算；Gemini 入口接受最大 `64 MiB` 正文。
5. 网关 Cargo 单测、发送器 Cargo 单测、编排与 V2 候选 Python 单测及双次确定性登记包校验全部通过。
