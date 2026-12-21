# Flower2API V2 准入修复实施与验证

1. 在交接指定的独立工作树 `/root/.local/state/flower2api-v2-review/permission-room.X6ItvHux/source` 从 `1b3ea1737` 开始。以 `agent-429.mdRDYm44/scheduler.py` 和固定 Magpie 源码作为回归对照，保留原 scope 和历史的脱敏证据。
2. 实现 CLI 驻留默认总上限（原始账号并发 + 1）× 2、显式覆盖和启动前的资源准入。修改 `images/account/tui_session.py` 的辅助准入、压力回收和原组探测。复用 `tui_reconnect.py` 的持久回执、`tui_kernel_admission.py` 的协调计数和实际退出释放语义。确认旧热核和共享账号目录的兼容。对原结果、并发取消、有效期及跨主体隔离补定向回归。
3. 沿 `services/gateway/src/service/gateway.rs`、`tui_reconnect.rs`、`runtime_transport.rs`、`tui_sender.rs` 核对从公开请求到传输预留和退出的时序。用已认证的判定身份合流同一进行中请求，原权限内容和错误按真实响应传播。增加针对并发相同正文、不同正文、取消和过期的现有 Rust 测试。
   单独贯通 V2 回收阈值的 GET/PUT、设置热加载、sender 私有准备与等待快照，验证保存后当前服务和旧工具时限继续存在。
4. 运行账号单测与网关定向 Cargo 测试。以既有 `deploy/flower2api/verify_tui_installed_direct_stock.py` 和 `fixtures/native_model_send` 的本机回环夹具构造真实 CLI 三后台会话。验证父会话结束后允许/拒绝判定、只投一次、满载回收、迟到 ID 与兄弟继续，并在请求并发仍为 4 时验证超过 5 个 CLI 驻留，记录多账号并行下的实际并发、内存及 PID。离线复现原失败及候选成功。
   以 SSH 节点实际 077 掩码复跑原版 CLI。核对首次容量目录及原受限空锁，由 UID 1001 实际读取并取得锁。
   复现 256 PID 下启动失败并核对 cgroup 拒绝计数。候选分别验证 256 名额的排队、回收、取消和原 ID，以及 448 名额的峰值 10。
   复跑九个普通 Read 驻留和跨核请求让位，核对原群组接回一次。测试节点锁争用零回收、1 GiB 节点余量下已启动的旧 CLI 无重复内存扣减。隔离真实权限判定检查临时绑定清理。让两份相同判定共同等待一次账号准入拒绝，逐一核 HTTP 429、Retry-After 和模型零投递。
5. 通过定向回归和复核后按实际改动打包。带 Rust 或固定宿主变更时跑标准构建、签发、兼容和 US 安装，再管理热激活。US 使用正规维护及逐回执对账，保留已运行工作。读回版号、内核活动摘要、工作进程、账号 13 就绪和 V1 四号修订后交用户实测。

验证基础命令沿工作树运行 `PYTHONPATH=images/account:services/orchestrator:deploy/flower2api python3 -m unittest discover -s images/account -p 'test_tui_*.py'`。Rust 使用当前目标发行的 `cargo test --locked` 定向用例和标准镜像 CI。回环上游使用合成凭据，测试脚本记录作业和实际模型投递次数。

## 联合候选验收

- v1.46.7 与 v1.46.8 候选使用相同账号并发、策略与容器资源。两边主轮及后台子代理公开请求均 11 个 200，Bash 执行一次。迟到 Read 原 ID 准入 200，投递一次。损坏 gzip 返回 400，空消息与 SDK 的不支持字段分别返回 422，三项均零模型尝试。
- 真实热切演练使用两份支持协调协议的运行件。旧核占满 9 个普通位后收起一个原 Read，37.3 秒时新轮进入新核。冷恢复的 Read 与另一条热续 Read 各接回原 ID 一次。
- 256 PID 复跑在 234 项时排队，33.03 秒按 30 秒阈值释放一组。新轮和两个 Read 回执均 200，两个原 ID 各一次，PID 内核拒绝和被取消请求投递均为零。448 PID 观测 10 个 CLI 和 274 项 PID。
- 三次独立判定各一次模型，结束后临时 HOME 清空且持久绑定增量为零。两份合流请求共享实际满队列导致的 429、Retry-After 及正文。三位后台 Agent 的实际权限阶段计数为 1、2、1，两项允许的 Bash 各执行一次，拒绝项带原 ID 交付。
- 上线先按标准链更新固定宿主、网关和账号发送器。US 安装前确认真实活动与待回执。热切后读取实际账号就绪，再交用户自测。
- 新一轮联合复核增加历史 Warmup、引用 Suggestion 且声明 Read 的普通输入，以及带工具的原厂建议正例。以旧版、升级、旧 PUT 和回退四步核对两项存量 `mock_allow`。V1、V2 验证两阶段的 Block 与 Severity、本地允许零投送和两组互逆的混合设置。隔离模型通过真实 V2 发送器给出 429，按公开请求号关联同次证据和页面标题。
