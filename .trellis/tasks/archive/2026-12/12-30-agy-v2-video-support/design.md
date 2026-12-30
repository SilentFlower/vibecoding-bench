# 技术方案设计：AGY V2 原生视频支持（Gemini 与 Messages 双入口）

> 基于写前红队（`rt-my9ujvfh-511850`）核查与用户最终拍板精简定稿：
> - 采纳：实时识别原厂编辑框 `couldn't attach <file>: media too large:` 转 400 `AGY_MEDIA_TOO_LARGE`、贯通 Messages/热回填结构化错误与嵌套字段路径、目录三态与通配匹配、放宽 Gemini 正文上限至 `64 MiB`、补齐 `count_tokens` 视频估算；
> - 按用户明确决策放弃：入口单文件 10/50 MiB 硬拦截、视频魔数校验（4 种视频均仅验非空有效 Base64）、Messages 按块名强卡大类校验、旧内核 `agy_video_media_protocol` 能力门禁。

## 1. 现有约束与真实锚点

### 1.1 真机实证事实（`agy-1.6.1` 二进制反汇编 + 断网回环实测 + `us` 线上只读观测）
- **原厂 TUI 粘贴支持**：`.mp4`（`video/mp4`）、`.webm`（`video/webm`）、`.mov`（`video/quicktime`）、`.avi`（`video/x-msvideo`）实测均触发 `1 media attached` 并原样透传（SHA-256 一致），`transcript_full.jsonl` 中 `USER_INPUT.media[]` 记录真实 `video/*` MIME 与 `/.user_uploaded/` 路径；`.wav`/`.pdf` 粘贴无效。
- **原厂静默剥离边界**：模型目录未声明支持对应视频 MIME 时会被 `FilterMedia` 静默剥离；`modelcatalog.matchSupportedMime` 按去分号参数+小写依次核对 `精确键 > type/* > */*`（不做别名映射）。
- **原厂超限提示**：实测 11 MiB PNG 与 51 MiB MP4 粘贴时，原厂在底部两条 `────` 分隔线夹住的编辑框内秒级输出 `> couldn't attach <filename>: media too large: <actual> bytes (max <limit>)`，附件计数为 0。
- **线上实况**：活跃账号 14/27/29 全部 17 个 Gemini 模型已观测 `video/mp4: True`、`video/webm: True`；Claude 系列仅图片 + PDF。

### 1.2 涉及模块与真实符号
- **网关（Rust）**：
  - `services/gateway/src/service/gemini.rs`：`BODY_LIMIT`（`16 MiB` → `64 MiB`）、新增 `AGY_VIDEO_MIME_TYPES`；
  - `services/gateway/src/service/gemini/tool_matching.rs`：`requested_media` 放行 4 种视频 MIME；Messages `tool_result` 对 `base64` 的 `image`/`video`/`document` 按 `media_type` 统一采集（`image`/`video` 未知 MIME 返回 `AGY_UNSUPPORTED_MEDIA_TYPE`，非 `base64` 与未知 `document` 保持普通 JSON）；
  - `services/gateway/src/service/gemini/messages.rs`：
    - `convert_request`：`("user", Some("image" | "video"))`（`base64`）直接投影 `inlineData`；`("user", Some("document"))`（`base64`）放行 `application/pdf` + `AGY_VIDEO_MIME_TYPES` + `AGY_IMAGE_MIME_TYPES`（保留 `title`/`context` 与 `text/plain`）；
    - `error_payload`：为 `AppError::AgyInput` 输出结构化 `error.code` 与可选 `error.field`；
  - `services/gateway/src/service/gemini/errors_and_disable.rs`：`agy_input_rejection` 新增 `"media_too_large"` → HTTP 400 `AGY_MEDIA_TOO_LARGE`；`public_input_field` 补齐 `functionResponse.parts[n].{inlineData|inline_data}` 与 `functionResponse.response.result[k].source` 固定白名单投影；
  - `services/gateway/src/service/gateway/count_tokens.rs`：`estimate_content_blocks_quarter_tokens` 新增 `Some("video")` 有界估算；
- **发送器（Rust）**：
  - `services/sender/crates/account-sender/src/agy_runtime.rs`：`finish_tools` `control_error` 透传白名单新增 `"media_too_large"`；
- **编排器（Python）**：
  - `services/orchestrator/agy_runtime/input_media.py`：新增 `VIDEO_MIMES` 并入 `INPUT_MIMES`，`_file_type_matches` 对 `VIDEO_MIMES` 仅校验 `bool(data)`（不做容器魔数拒绝）；
  - `services/orchestrator/agy_runtime/models.py`：`decode_media_support` 规范化键名并支持 `精确键 > type/* > */*` 通配（显式精确 `False` 优先，不合成未声明键，保留 `supportsImages` 兼容）；
- **AGY V2 内核（`agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/`）**：
  - `input_media.py` & `models.py`：与编排器同步；
  - `tui_history.py`：新增 `VIDEO_SUFFIXES`、`MEDIA_SUFFIXES` 与 `AttachmentTooLarge(InputError)`；`attach_images()` 查 `MEDIA_SUFFIXES`，`_wait_attachment_count()` 实时扫描编辑框两道 `─` 之间文本，命中 `couldn't attach <filename>: media too large:` 立即抛 `AttachmentTooLarge(field=...)`；`inline_media()` 放行 `MEDIA_SUFFIXES`、标记 `type='video'`、保留诊断 `field`（已被 `prompt_sha256` 排除）；`_image()` 对视频返回 `{'video': n, 'mimeType': ...}`；
  - `tui_messages_history.py`：`_PASSTHROUGH_ERROR_CODES` 新增 `'media_too_large'`；`_block_media_part()` 统一识别 `base64` 的 `image`/`video`/`document`（按 `media_type` 匹配）；`extract_tool_result_media()` 保留 `field` 供忙态挂图报错定位，并对视频产出 `{'video': global_count, ...}` 入 `_steer_images`；
  - `tui_caller_tools.py`：`plan_steer` 含视频时使用中性媒体附件提示语；
  - `interactive.py`：`text_turn` 纯附件兜底区分 `has_video`；`_steer_messages` 遇 `media_too_large` 直接向上透传（不误转 502）；`_answer` 核验 `USER_INPUT.media` 放行 `('image/', 'video/')`；
  - `tui_rejections.py`：`CODE_FIELDS` 新增 `'media_too_large': '/body/contents'`；
  - `tui_supervisor.py`：`finish_tools` 透传 `InputError` 的受控 `STANDARD_FIELD`（`f'{error}:{error.field}'`）；`_execute` 异常透传白名单新增 `'media_too_large'`；
- **确定性登记包**：`services/orchestrator/agy_kernel_release.py` 与 `deploy/flower2api/SYSTEM-UPDATES.md`。

## 2. 精确契约与失败/回滚路径
- **无新增 DB 表、配置开关、镜像依赖或协议协商位**；
- **写前失败零污染**：`attach_images()` 在 `terminal.send(prompt)` 前触发 `AttachmentTooLarge` 时，`may_have_submitted` 仍为 `False`，`_turn()` 关闭脏终端、原子恢复 `session.json` 至 `restore` 并以 `BeforeSendRejected` 返回 HTTP 400 `AGY_MEDIA_TOO_LARGE`；临时视频文件随 `TemporaryDirectory` 自动销毁；
- **忙态热工具轮失败**：`_steer_messages()` 透传 `AttachmentTooLarge`，关闭脏终端并返回 HTTP 400 `AGY_MEDIA_TOO_LARGE`，已核对前缀归档以便客户端缩小附件后安全继续；
- **模型目录三态**：缺键（且无通配）→ 503「媒体能力尚未观测」；显式 `false` → 400 `AGY_MEDIA_UNSUPPORTED`；精确 `true` 或通配 `true`（未被精确 `false` 覆写）→ 放行。

## 3. 验证计划
- Rust 单测：网关 `gemini`（`messages`、`auto_disable_and_media`、`count_tokens`）与发送器 `account-sender`；
- Python 单测：`services/orchestrator/test_agy_runtime.py`、`deploy/flower2api/test_agy_artifact.py`、`test_tui_checkpoint_resume.py`；
- 双次确定性重建 `agy-1.5.20-registered-candidates.tar.gz` 核验；
- 断网容器真实 `agy-1.6.1` 端到端回环实测（4 种视频正常轮透传 + 忙态 `steer` 挂 `.mp4` + 11 MiB PNG / 51 MiB MP4 秒级识别转 `AttachmentTooLarge`）；
- 写后 `ftl-check` 与 `ftl red-team --mode diff`（附 `--context` 注明用户明确放弃的校验项）。
