# 技术方案设计：AGY V2 支持 PDF（用户消息与工具回包渲染转 PNG）

> 写前只读红队（`rt-mxvq1rbb-1a8b4b`，Codex）7 条意见（6 P1 + 1 P2）已全部核实源码并采纳修订。

## 1. 现有约束与真实锚点

### 1.1 真机实测事实（`agy-1.5.20` 与 `agy-1.6.1` 断网回环）
- **原厂 TUI 粘贴 `.pdf` 失效**：实测两版 AGY TUI 编辑器直接粘贴 `.pdf` 文件路径均返回 `attachment_count=0`，无法以原生 PDF 附件投递。
- **原厂 MCP `image` 回包存在大文件卸载陷阱**：实测两版在 MCP `tools/call` 回包返回单张 50KB+ PNG 时，原厂直接将图片卸载成容器内路径（`[Resource offloaded to file:///...]`，`functionResponse.parts` 内 `inlineData` 为空 `got_count=0`），模型完全看不到图。
- **原厂 TUI 普通附件与忙态 `steer`（`send-immediately`）挂图通道均无损打通**：
  - 用户轮 `attach_images()` 单轮粘贴 20 张 PNG 仅耗时 `0.82s~0.84s`；实测单轮粘贴 **100 张高熵 PNG（原始 20.65 MiB）** 在 `1.5.20`/`1.6.1` 仅耗时 `~2.7s` 且原厂自动转码为 `image/jpeg`（发往上游体积压缩至 `7.09 MiB`），**100/100 张 `inlineData` 完整送达**。
  - 忙态工具等待期（`hold_last=True` 暂扣末笔 MCP 回包期间），先调 `tui_history.attach_images()` 再写 `steer` 文本，实测 `1.5.20`/`1.6.1` 均在 `1.1s` 内以 `USER_INPUT` + `media` 数组（`[{'mime_type': 'image/png', 'uri': '...'}]`）写入 `transcript_full.jsonl` 并将 `inlineData` 紧跟在 `functionResponse` 之后送往上游，**零重启、零分叉、完整保留会话前缀缓存**。
- **`pypdfium2==5.15.2` 镜像内实测**：
  - `linux/amd64` 唯一纯预编译 wheel 仅 `3.83 MB`（解压 `9.4 MB`），无需新增任何 `apt` 系统包（零 `apt` 层缓存失效），内置 PDFium Standard-14 字体在无 `/usr/share/fonts` 的精简容器内仍可清晰渲染标准文本 PDF；
  - 20 页 A4 PDF 按 `144 DPI / max_edge=1568px` 渲染为 PNG 实测耗时 `2.17s`，`VmPeak=123 MB / VmHWM=97 MB`；100,000×100,000 pt 畸形画幅被 `scale` 钳制在 `1568×1568px`；损坏 PDF 立即抛 `PdfiumError`。

### 1.2 涉及模块与真实符号
- **账号镜像与制品验收**：
  - `images/v3/agy-tui-requirements.txt`：新增 `--require-hashes` 锁定的 `pypdfium2==5.15.2`；
  - `images/v3/Dockerfile`（`account` 阶段）：新增标签 `vibebench.agy-pdf-render-protocol="1"`；
  - `deploy/flower2api/verify_agy_images.py` & `deploy/flower2api/test_agy_images.py`：在 `--read-only --cap-drop ALL --network none` 账号镜像探针中以生产真实启动方式（`python3 -I -B`）验证 `pdf_render.py` 渲染多页 PDF 输出合法 PNG（采纳 P1-1）。
- **编排器能力协商与网关协议/准入**：
  - `services/orchestrator/agy_environment.py`：`transport()` 仅在 `tui and labels.get('vibebench.agy-pdf-render-protocol') == '1' and 'pdf_render.py' in metadata['files']` 时下发 `agy_pdf_render_protocol: 1`（采纳 P1-4）；
  - `services/gateway/src/service/runtime_transport.rs`：`RuntimeBinding` 与 `PreparedTransport` 新增 `agy_pdf_render: bool`（同时兼容旧编排器缺省 `false`）；
  - `services/gateway/src/service/gemini/messages.rs`：`convert_request`（用户消息 `document` 块：`base64 + application/pdf` → `inlineData` 含可选 `displayName`、可选 `context` 前置文本段；`text + text/plain` → `text`；其他 `url`/`file` 等来源保持 400 拒收）；
  - `services/gateway/src/service/gemini.rs`：
    - `requested_media(&body, messages_protocol)`：在 Messages 入口补采 `functionResponse.response.result[]` 中 `document(application/pdf)`；
    - 在 `execute()` 的 `claim.finish` 与 `submit` 之前，若 `media.contains("application/pdf") && !transport.agy_pdf_render`，直接 fail-closed 返回 HTTP 503（拦截旧镜像与旧钉选内核把工具 PDF 当裸 base64 JSON 透传，采纳 P1-4）；
    - `agy_input_rejection`：新增 `pdf_conversion_limit` → HTTP 400 `AGY_PDF_CONVERSION_LIMIT` 与 `agy_pdf_renderer_unavailable` → HTTP 503 清晰提示；
    - `ContinuationClaim::finish`（L963）：遇到 `agy_pdf_renderer_unavailable` 对应 503 时禁止误等 `history_closed`（采纳 P1-5）；
  - `services/gateway/src/service/agy_account.rs`：`agy_media_support`（`application/pdf` 统一按 `image/png` 视觉能力准入，兼容旧 `png_inputs` 快照）；
  - `services/gateway/src/service/agy_runtime.rs`：`finish_tools` `control_error` 透传列表同时新增 `pdf_conversion_limit` 与 `agy_pdf_renderer_unavailable`（采纳 P1-5）。
- **AGY V2 内核（共享源码，覆盖 `1.5.20-v2` 与 `1.6.1-v2`）**：
  - `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/pdf_render.py`（新增）：独立隔离短命子进程渲染器：
    - 使用 `subprocess.Popen([sys.executable, '-I', '-B', str(Path(__file__).resolve()), ...], start_new_session=True)` 启动，**不使用 `preexec_fn`**（采纳 P1-2）；
    - 子进程入口在 `import pypdfium2` 之前显式向 `sys.path` 注入固定受信路径 `/opt/v3/python`（当该目录存在且非符号链接时，解决 `-I` 忽略 `PYTHONPATH`，采纳 P1-1），并自主设置 `RLIMIT_AS = 512 MiB` 与 `RLIMIT_CPU = 20s`（采纳 P1-2）；
    - 经 `stdin` 收原始 PDF 字节、`stdout` 发长度前缀二进制 PNG 帧，零临时文件、适配 `--read-only`，超时/取消/超字节上限立即 `os.killpg(proc.pid, SIGKILL)` 回收；
  - `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_history.py`：
    - 复用 `input_media.media_part` 的 `%PDF-` 魔数与 Base64 校验新增 `inline_media`，支持 `application/pdf`；
    - `native_history` / `client_history` 支持接收可选 `expand_pdf` 渲染回调：先渲染出确切页数 PNG 再生成附件序号引用（如 `{'images': [1, 2, 3], 'mimeType': 'application/pdf', 'rendered_pages': 3, 'total_pages': 3}`），彻底消除多页 PDF 与普通图片混排时的编号错位（采纳 P1-6）；
  - `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_messages_history.py`：
    - `archive_images` 扩展处理 `type == 'document'`（`base64 + application/pdf`），按实际展开的 PNG 范围写入引用；
    - 新增共享 `extract_tool_result_media` 供热续轮 `finish_tools` 抽取 Messages `tool_result` 中的 `document(application/pdf)` 与 `image` 块；
  - `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/interactive.py`：
    - `text_turn` 接收 `application/pdf` 轻量校验项（不在此处提前拼接含多页 PDF 序号的 `displayName` 文本，延后至展开完成后按实际 PNG 序号范围生成，采纳 P1-6）；
    - `Conversation._steer_messages` 支持在忙态首片前置 `attach_images(..., clear_previous=...)` 挂图；
    - `_answer` 同步核验 steer `USER_INPUT.media` 数量；
  - `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_caller_tools.py`：`plan_steer` 支持携带 `steer_images`（当工具回包抽取出 PDF/图片附件时必走 `steer` 通道，MCP 回包仅留干净文本与附件索引）；
  - `agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime/tui_supervisor.py`：
    - `submit()` 仅在主控线程做 O(ms) 轻量校验（`type: 'pdf'` 入 `current_images` 并以原始 PDF 摘要参与 `prompt_sha256`）；
    - `_execute()` 在工作线程内、**发布停放恢复的 `staged_db`（`_replace_database`）与进入 `_turn()` 写 `active_state` 之前**统一分配页数预算（当前轮优先，历史/停放尾批从新到旧分配剩余配额）并完成 PDF 渲染、附件编号生成与截断提示拼装；失败时清理 `staged_db` 并走 `BeforeSendRejected` 完整保留原 `.db` 与 `session.json`（采纳 P1-3、P1-6）；
    - `finish_tools()` 在自身独立线程、进入条件锁写 `job.receipt` 之前完成 Messages `tool_result` 的 `document(application/pdf)` / `image` 抽取与子进程渲染，失败直接回 `control_error` 而不伤原等待中的工具轮。
- **双 V2 确定性登记包**：`services/orchestrator/agy_kernel_release.py`、`deploy/flower2api/SYSTEM-UPDATES.md`、相关单测与活规范。

### 1.3 遵循的 `.trellis/spec/` 不变量
- 严禁放开 AGY 容器内置 `read_file` 或扩大 `flower-agy-tui` 工具白名单，坚守 `tools: []` 与 `commandExecutionPolicy: "off"` 安全边界。
- 严格不引入新 DB 表、新账号配置开关或破坏性回滚状态；不破坏 `body` 原始结构与 `_history_key` / 重放幂等语义。
- 严禁在 `submit()` 控制线程阻塞执行重型渲染；严禁在多线程监督器内使用 `preexec_fn`。

---

## 2. 方案对比（最简基准 vs 完整方案）

| 维度 | 方案 A：独立子进程 `pypdfium2` 转 PNG + 复用 `attach_images` 与忙态 `steer` 挂图 + 能力位门禁（✅ 推荐） | 方案 B：安装 `poppler-utils` + 新增账号开关/DB 迁移 + 热续轮强制重启冷导入 |
| --- | --- | --- |
| 核心思路 | `agy-tui-requirements.txt` 固定 `pypdfium2==5.15.2`（3.83 MB wheel，零 `apt` 改动）；独立子进程设限转 PNG；复用既有 `agy_environment`/`PreparedTransport` 能力位协商拦截旧镜像与旧钉选内核；用户轮/冷导入走 `attach_images()`，热 `tool_result` 走实测验证的忙态 `steer` + `attach_images()`（同进程零重启保缓存） | `apt` 引入 `poppler-utils` + 14 个系统包（破坏 CI `apt` 缓存）；新增账号开关列与前端表单项；热 `tool_result` 读 PDF 时强杀进程冷导入（击穿前缀缓存） |
| 改动范围 | 镜像 requirements/label + 编排器 1 文件 + 网关 5 文件 + V2 内核 6 文件 + 确定性登记包与测试，零 DB 迁移、零前端改动 | 额外增加数据库迁移、网关/前端开关、系统依赖层重建，且热读 PDF 体验劣化 |
| 优点 / 风险 | 零 `apt` 漂移、子进程崩溃隔离、热续轮零缓存击穿、旧内核零裸 base64 泄漏；无内嵌字体的冷门 CJK PDF 偶发缺字形（现代导出 PDF 均内嵌字体） | 改动面大、引入不必要开关与缓存击穿 |
| 取舍结论 | ✅ **采纳** | ❌ 过度设计且劣化缓存 |

---

## 3. 精确契约与数据 / 接口变更

### 3.1 协议、能力协商与错误码契约
- **Anthropic Messages `/v1/messages`**：
  - 用户消息 `content[]` 新增放行 `{"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "<b64>"}}`（可选 `title: str` 映射 `inlineData.displayName`；可选 `context: str` 作为紧邻前置文本段；忽略 `cache_control`/`citations`）与 `{"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": "<text>"}}`（转普通 `text` 块）。
  - 其他 `document` 来源（`url`、`file`、`content`）或非白名单 `media_type` 保持 HTTP 400 拒收。
  - `tool_result.content[]` 中的 `document(application/pdf)` 与 `image` 块保留原始投影进入 `functionResponse.response.result`，不改历史摘要与回执身份；`requested_media(&body, messages_protocol)` 在 Messages 入口补采 `document(application/pdf)`。
- **Gemini `/v1beta/models/...`**：
  - 既有 `inlineData`/`inline_data`（`mimeType: "application/pdf"`）与冷历史 `functionResponse.parts[].inlineData` 均由同一渲染链承接。
- **模型媒体能力映射**：
  - `AccountService::agy_media_support` 对 `"application/pdf"` 统一按 `"image/png"` 检查 `media_inputs[model]["image/png"]`（兼容旧 `png_inputs[model]`）；无视觉能力的模型仍返回 HTTP 400 `AGY_MEDIA_UNSUPPORTED`。
- **能力协商门禁（`agy_pdf_render_protocol`）**：
  - 账号镜像发射 `LABEL vibebench.agy-pdf-render-protocol="1"`；
  - `agy_environment.py` 仅当 `tui` 且账号镜像具备该标签且已选内核清单含 `pdf_render.py` 时，在 `binding` 下发 `agy_pdf_render_protocol: 1`；
  - 网关在 `execute()` 派发 `submit` 或 `claim.finish` 前，若 `media.contains("application/pdf") && !transport.agy_pdf_render`，直接返回 HTTP 503（「当前账号镜像或已选内核尚未支持 PDF 渲染，请升级账号镜像并切换至新版 V2 内核后重试」），同时兜底拦截旧钉选内核把 `tool_result` PDF 当裸 base64 JSON 透传。
- **新增受控错误码**：
  - `pdf_conversion_limit` → 网关映射 HTTP 400 `AGY_PDF_CONVERSION_LIMIT`（「PDF 转换超过文档数、页数或输出大小上限」）；
  - `agy_pdf_renderer_unavailable` → 发送器 `finish_tools` 沿 `AGY_TOOL_INPUT_REJECTION` 透传、网关映射 HTTP 503（「当前账号运行镜像未安装 PDF 渲染依赖，请升级账号镜像后重试」）且在 `ContinuationClaim::finish` 跳过 `history_closed` 等待；
  - 损坏/加密/零页 PDF → 复用既有 `invalid_gemini_media`（HTTP 400 `AGY_INVALID_MEDIA`）。
- **持久化与迁移**：**无新表、无数据库迁移、无前端改动**；回滚旧版本零阻断。

### 3.2 PDF 渲染预算、编号一致性与隔离参数
- **数量与页数预算**：`PDF_MAX_DOCUMENTS = 10`、`PDF_MAX_TOTAL_PAGES = 100`（单轮所有 PDF 合计最多渲染 100 页 PNG，对齐 Anthropic 官方 Messages PDF 100 页上限，并经 `1.5.20`/`1.6.1` 真机 100 张图实测验证）。
- **优先配额与超 100 页说明**：
  - 同一轮同时存在历史/停放尾批 PDF 与当前轮 PDF 时，先为**当前轮 PDF** 保留页额，剩余页额再按从新到旧分配给历史 PDF；
  - 单份 PDF 超出可用页额（且可用页额 ≥ 1）时，按顺序渲染前 `k` 页，并向本轮 `prompt` 或 `steer` 文本附加显式说明（`[提示：PDF 共 M 页，受单轮 100 页上限约束仅渲染了第 1–k 页为图片附件，其余页面未包含]`）；
  - 若当前轮出现多份 PDF 且轮到某份当前 PDF 时剩余页额已为 0，抛 `pdf_conversion_limit`（HTTP 400）；历史旧 PDF 无剩余页额时在历史记录中标记 `[已省略：超出单轮 100 页 PDF 渲染配额]` 而不阻断当前轮。
- **附件序号严格对齐**：
  - 所有历史/停放尾批与当前轮 PDF 在生成最终历史文本、`_image_order_note` 与 `本轮附件名称（按序号）` 之前完成页数分配与渲染，历史引用与名称标签一律按实际送入 `attach_images()` 的 1-based PNG 序号范围标注（如 3 页 PDF 占 `1-3`，随后的截图占 `4`）。
- **自适应分辨率与字节预算**：
  - 三档按计划渲染页数自适应：`≤ 10` 页 `144 DPI / max_edge=1568px`、`11~30` 页 `108 DPI / max_edge=1280px`、`31~100` 页 `96 DPI / max_edge=1024px`；
  - 单轮总渲染输出上限 `PDF_MAX_OUTPUT_BYTES = 32 * 1024 * 1024`（32 MiB 原始 PNG 字节）；任一页超预算则按 `72 DPI / max_edge=896px` 降档重试该份 PDF 一次，仍超限抛 `pdf_conversion_limit`。
- **子进程隔离参数**：
  - `subprocess.Popen([sys.executable, '-I', '-B', str(pdf_render_path), ...], stdin=PIPE, stdout=PIPE, stderr=PIPE, start_new_session=True)`（禁用 `preexec_fn`）；
  - 子进程入口先显式把受信 `/opt/v3/python` 插入 `sys.path` 并设 `RLIMIT_AS=512 MiB`、`RLIMIT_CPU=50s`，再 `import pypdfium2`；
  - 父进程轮询 `cancelled` 与 `min(until, now + 45s)`，超时、取消或输出超限立即 `os.killpg(proc.pid, SIGKILL)` + `wait()` 彻底回收。

---

## 4. 并发、超时与失败回滚路径

- **主控线程零阻塞**：`submit()` 仅复用 `input_media` 做 base64 + `%PDF-` 轻量校验；用户轮与冷历史/停放恢复渲染在 `_execute()` 工作线程执行，热工具结果渲染在 `finish_tools()` 独立线程（条件锁之外）执行，不阻塞同账号并发请求与取消信号。
- **写前失败零脏状态**：
  - 停放恢复路径（`_resume_checkpoint`）在 `_replace_database(staged, source)` 之前完成尾批与当前轮全部 PDF 渲染与预算校验；任一失败立即清理 `staged_db` 并走 `BeforeSendRejected`，原 `.db` 与 `session.json`（含 `planner_sha256`）原封不动，订正回填仍可复用停放检查点。
  - 普通轮/冷导入渲染失败在 `_turn()` 写 `active_state` 之前抛 `BeforeSendRejected`，`session.json` 保持原确认点不变。
  - 热 `tool_result` 渲染失败在 `finish_tools()` 写入 `job.receipt` 之前返回 `control_error`，原等待中的工具轮保持存活。
- **忙态 `steer` 挂图失败收口**：
  - `_deliver()` 阶段二（`hold_last=True` 暂扣末笔 MCP 回包期间）若 `attach_images()` 或 `steer` 确认超时/停滞，在释放末笔 MCP 前统一抛 `InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_steer_failed')`（绝不降级把原始 PDF base64 JSON 灌进 MCP），原进程确认物理收口且零可见输出后，网关按既有状态机将回执结算为 `orphaned`，**允许后续同体 HTTP 重试经历史分叉（`tui_history_fork`）恢复**（采纳 P2-1）。
- **跨代 `upgrade.db` 兼容**：忙态 `steer` 挂图写入 `.user_uploaded/`；`1.6.1` 既有 `reject_external_media` 机制在跨代交接遇此标记时自动回落标准历史重导入。

---

## 5. 真实行为验证计划

1. **隔离 PDF 渲染器与 V2 内核单元测试**（`test_tui_checkpoint_resume.py` + `test_agy_artifact.py`）：
   - 以生产真实 `-I -B` 启动命令实测 `pdf_render.py` 渲染多页 PDF、100,000pt 超大画幅钳制、超 20 页顺序截断与显式提示、损坏/零页 PDF 返回 `invalid_gemini_media`、缺少 `pypdfium2` 返回 `agy_pdf_renderer_unavailable`、取消/超时触发 `killpg(SIGKILL)` 回收；
   - 停放恢复遇到坏 PDF 时验证原 `.db` 摘要与 `session.json` 未被修改，且订正后的回填仍可复用原停放检查点（覆盖 P1-3）；
   - 多页 PDF 与普通图片混排（含冷历史 + 当前轮 `displayName` + 历史截断 + 停放尾批）验证附件引用编号与 `attach_images()` 实际 PNG 序号 100% 一致（覆盖 P1-6）；
   - `finish_tools()` 独立线程抽取 Messages `tool_result` `document(application/pdf)` 与 `image` 块，坏 PDF 不破坏原等待工具轮；
   - `_deliver()` + `_steer_messages()` + `_answer()` 核对忙态挂图与 `USER_INPUT.media` 数量一致性，以及贴图失败禁降级裸 base64 并抛 `native_tool_steer_failed`；
   - 双次确定性双 V2 登记包构建核验。
2. **编排器与 Rust 网关测试**（`test_agy_kernel_selection.py` & `cargo test --lib -- gemini:: agy_account:: agy_runtime:: runtime_transport::`）：
   - 编排器仅在账号镜像具备 `vibebench.agy-pdf-render-protocol="1"` 且已选内核含 `pdf_render.py` 时下发 `agy_pdf_render_protocol=1`；
   - Messages `document` 块（`base64 application/pdf`、`text/plain`、`title`/`context` 映射、拒绝 `url`/`file`）；
   - Messages `tool_result` 含 `document(application/pdf)` 进入 `requested_media` 与 `agy_media_support` 按 `image/png` 准入；
   - 旧镜像或旧钉选内核（`agy_pdf_render=false`）在用户消息与 `tool_result` 含 PDF 时均于派发前 fail-closed 返回 HTTP 503（覆盖 P1-4）；
   - 发送器 `finish_tools` 透传 `pdf_conversion_limit`（→ 400）与 `agy_pdf_renderer_unavailable`（→ 503 且不误等 `history_closed`，覆盖 P1-5）。
3. **镜像验收与真实 `agy-1.5.20`/`agy-1.6.1` 端到端回环实测**：
   - 更新 `verify_agy_images.py` & `test_agy_images.py`，在断网只读容器以生产 `-I -B` 启动命令真渲染多页 PDF；
   - 在容器内安装 `pypdfium2==5.15.2` 后挂载改动后内核，用真实 `agy-1.5.20` 与 `agy-1.6.1` 端到端实测：① 用户消息附带多页 PDF 渲染出图送达上游 `inlineData`；② 热工具轮 `Read` 返回 PDF `document` 块经忙态 `steer` 挂图送达上游 `inlineData` 且 `transcript_full.jsonl` 精确核对通过。
4. **写后 Diff 红队**：实施验证完成后执行 `ftl red-team start --mode diff`（最多 2 轮）。
