# 实现状态

- Brief 确认：request `8927065d-3e10-4423-a05a-5024d3b697de`，receipt `6d6ed691-c81c-448c-99a9-c90994d30e2c`，source=policy_timeout，action=implement；激活与路由动作的 started、completed 已记账。
- 任务为 `completed`，Close 为 `closed`。实现和 Check-All 均走 inline，来源 route-prefs。
- 业务源码位于 `.deploy/v2-tool-continuation-20261201/source`，分支 `fix/v2-tool-continuation`，基线 `f7759f9a6899e323004d904c4ed28924f181a3dd`。主工作区负责当前会话路由，任务材料同步到隔离源码。
- 用户要求：按 Magpie 的原进程／原生历史／完整历史顺序恢复；保留旧窗口；核对缓存；公开合法输入沿现有合同；鉴权、工具归属和防重沿原机制。

## 根因与实现

- 首次异常是 `/begin` 回复 4,454,127 字节，超过 Mod 的 4,194,304 字节单次回复上限。图片尺寸文字此前触发了提前分叉。受控异常在通用 abort 中丢失，提交认领继而保留。
- 2.1.321 大历史另触发 `/direct/permit` 请求副本超过 4,194,304 字符，补齐对应方向的分段传输。
- 已实现原组及未决恢复优先。既有 `tool_history_changed` 在准备阶段承接合法完整历史。普通回执旁的用户图文冻结后交给原步骤。
- `/begin`、`/results` 使用同 actor 临时编号分段。`/direct/permit` 的副本完整拼接后使用原单次许可，实际 HTTPS 正文保持原值。
- 首错保留受控阶段和异常类型。明确未提交时传递私有 `before_send` 事实，网关沿原方法归还认领。来源格式识别复用网关版本准入。

## 验证证据

- 日志根目录：`.deploy/v2-tool-continuation-20261201`。
- `python-full.log`：223 项通过。`rust-full.log`：864 项通过，22 项按仓库配置忽略。
- `cli-{293,321}-{off,5m,1h}.log`：六组通过。原进程续接、真实 Read 一次、旧失败分叉追加继续返回 200；每组模型请求四次，覆盖根轮、续轮、旧窗继续及约 5.3 MB 多图历史。
- `cli-before-model.log`：注入许可前失败返回 503；失败阶段模型零新增，原回执重试成功。
- `agent-cache.log`、`agent-interrupted.log`：父子 TTL、子代理断流、发送器重启、SSE／降额 JSON 回退、慢读和单次工具执行通过。
- `parallel-restart.log`：普通 API 两个工具逆序图文回执、发送器重启、完整内容及原响应重读通过，累计模型请求两次。
- `api-unmarked.log`：普通 API 无显式缓存断点的磁盘恢复保留全部业务内容，重读沿同一回复。CLI 重建原生上下文会改变模型消息前缀。模拟用量只验证透传，真实缓存命中率在上线后核对。
- Web 资源构建、Bookworm 配套网关／发送器构建通过。容器使用 `bookworm-target/debug/` 两个二进制，并显式指定 `--sender /verification/account-sender`。
- `cargo fmt --check` 的基线有 274 处格式差异，当前 273 处；新增区域已局部核对。
- 薄内核构建产物：`kernel/e9b60ab4ba0ee3b40f1ead0aeb0dc73405669951c8ac05e4a0118b03bae56de8`。

## 当前交接

- Check-All full 已通过，CHK=0、FBK=0；DOC-001 已纠正测试命令和机械过期状态。
- Update-Spec 为 `written`，权威文件为 `.trellis/spec/orchestrator/backend/account-runtime-v3.md`。已核对六节合同、源码签名和 `git diff --check`。
- 业务及规范 18 个文件已提交推送至 `fix/v2-tool-continuation`。任务完成态和 Close 已由 helper 写入，9 个任务文件使用独立记录提交同步。
- 生产更新、原窗口真实响应及真实提供方缓存读写沿项目发布 SOP 验收。
