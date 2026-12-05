# 实施与验证计划

实施与测试工作区：`/root/project/flower2api-v2-upstream-session-pool`，分支 `feat/claude-v2-upstream-session-pool`。

## 开工前

- [x] 由 `trellis-task-brief` 完成完整 Brief 展示与适用确认，取得有效授权后执行 `task.py start`，进入 `trellis-route(target=implement)` 的单代理路径。
- [x] 从固定基线 `fc986626a7d900028221c2f752a6349145ea6bcb` 创建独立检出目录与 `feat/claude-v2-upstream-session-pool` 分支。
- [x] 读取该检出目录的 AGENTS 和相关规范，核对本任务研究所列类型及实际调用方，记录干净基线和既有测试结果。

## 顺序实施

1. [x] 实现 V2 池的持久成员、作用域绑定和生命周期保护。使用追加迁移及账号范围原子事务，接入实际状态查询与事件只读查询。
2. [x] 增加正式原生池协议协商，联通 `TuiReservation`、发送器和 `tui_source.py`。分别保留 fixture 及旧组件合同。
3. [x] 扩展可信工作区绑定，分离唯一目录号与上游运行 ID，完成严格解析、原子发布和旧记录兼容。
4. [x] 同步 CLI 启动、热 actor、冷历史读取/导入、分支、`--resume` 与 `DirectModel` 绑定。将执行及有效回执关联到持久保护。
5. [x] 处理首次提交崩溃、取消、worker 重启、重复工具结果和迟到生命周期事件，保证原绑定恢复与单次交付。
6. [x] 接通请求/结果及客户端会话遥测映射，诊断使用实际生效 ID 与模式，核对保护状态和管理端计数。
7. [x] 验证开关、TTL、容量缩小、新旧版本混用和回滚衔接，补齐必要的兼容写法或排空操作说明。

## 验证计划

命令从独立检出目录执行。新增测试以行为为依据，覆盖 PRD 的 AC1 至 AC6。

```bash
cargo test --manifest-path services/gateway/Cargo.toml upstream_session_pool
cargo test --manifest-path services/gateway/Cargo.toml tui_workspace
cargo test --manifest-path services/gateway/Cargo.toml tui_native
python3 -m unittest discover -s images/account -p 'test_tui_*.py'
python3 -m unittest discover -s services/orchestrator -p 'test_tui_*.py'
```

- 存储测试覆盖 Redis/Memory 配置、SQLite/PostgreSQL、两种刷新策略、并发首次分配、查询只读、清理、账号删除归属、容量缩小和重启恢复。
- 原生验收覆盖至少 8 个真实聊天、容量 4、同池 ID 的独立历史、真实工具及子代理、反序交回、根工具等待跨 TTL、子代理等待跨 TTL。
- 通过将成员放到 TTL 窗口末端并等待真实过期验证 TTL，分别核对有效回执 3599 秒和到期 3600 秒边界。
- 重启 worker 并恢复原 CLI 历史，核对最终模型请求的元数据、请求头、事件会话字段及各自上下文标记。
- 使用受支持的真实 CLI 版本连接本地模拟上游，保留实际出站证据。模拟上游避免产生付费模型请求。
- 持久分配的重启恢复由双数据库连接测试覆盖。私有绑定重复发布、提交前取消、提交账本、重复回执和迟到工具阶段沿已有一次性提交测试及新增绑定测试验收。真实验收在工具等待期间重启发送器。
- 独立 PostgreSQL 15 实例执行原子限容与跨 TTL 测试。真实 CLI 2.1.293、2.1.321 分别经过完整网关和发送器验收。脱敏摘要存放于 `research/native-293.json` 与 `research/native-321.json`。
- 旧组件读取新记录、旧热会话开启池、新组件关闭池、缩容保护排空、旧网关/发送器配对分别验收。
- V1 既有池、标题、普通 API、无池 V2 和遥测开关运行有针对性的回归。
- 使用最终代码对应的测试名称完成项目规定的 Rust 格式、编译/静态检查与 Python 检查，汇总一次可审计证据。

## 评审与交付

- [x] 验收脚本经过正式网关、发送器、Python 源及真实 CLI，移除原理实验中人工保存映射的夹具替代。
- [x] 各验收项回填证据路径和结果，待验证项明确标识。证据见 `research/pool-evidence.md`、`research/native-293.json` 和 `research/native-321.json`。
- [x] 通过 `trellis-route(target=check)` 进入 Check-All，完成本任务三维审查与最终回归。全仓继承问题及验证边界见研究证据。
- [x] 更新 V2 池保护、恢复和协议规范，保留 V1 合同。规范写入边界、链接及源码签名核对通过。
- [x] 提供精确文件范围的 Git 计划及上线前核对说明，按已确认的项目 Push gate 完成业务代码交付并同步任务记录。

## 回滚点

- 新增数据库结构单独登记，旧数据保持原归属。降级兼容需先通过旧读取器和现有回执恢复路径验证。
- 使用账号开关控制后续新会话的池行为，已绑定执行与有效回执自然排空。
- 协议协商失败采用已验证的旧组件路径，并记录实际发送模式。
- 生产切换及数据库线上操作沿既有部署 SOP 在后续单独执行。


## 本轮修复与重检

- [x] 统一 UUID 大小写校验，保留既有运行 ID，覆盖旧持久记录与续轮。
- [x] 兼容 `.pool.json` 扩展字段并保留原有核心校验。
- [x] 前置关闭池的新会话快速返回，验证不获取数据库写事务和账号锁。
- [x] 替换临时脚本的全仓条件，验证范围外 staged/unstaged/untracked 内容保持。
- [x] 完成针对性验证与 Check-All 重检；本轮四项用户指定修复通过，规划、实现假设、完整性与规范三个维度均通过。
- [x] 补记现有规范中的 UUID、扩展字段和关闭快速返回合同；指定规范格式检查和九个实现/验证入口反向核对通过。
- [x] 已按用户确认的精确计划完成业务修复提交和推送，任务记录沿同一计划同步。

本轮验证命令、最终源码摘要和适用边界见 `research/pool-evidence.md` 的兼容修复段，以及 `research/repair-native-293.json`、`research/repair-native-321.json`。

## 本轮误拦修复

- [x] 调整 Rust 与 Python 对无关历史条目的读取和使用，验证正常启动、恢复、扩展字段及错误绑定。
- [x] 调整普通新会话的池能力协商，覆盖漏报和降版，以及续轮与固定身份保护。
- [x] 对照开发前 `fc986626a` 和当前已提交版本，精确收回本轮共享入口放宽与性能草稿。


## 最新范围验证

- [x] 核对原字符串入口、旧调用方及原版本规则，保留已确认修复和范围外改动。
- [x] 运行两处误拦的正常/异常专项与 Rust/Python 回归，核对最终源码对应关系。
- [x] 按收敛后的差异完成 Check-All，进入规范同步及新的精确 Git 计划门禁。


## 最新实施分工

- 原窗口统一负责本轮实现、审查与收尾，复用功能检出中的 `tui_workspace.rs`、`tui_sender.rs`、`tui_workspace_launch.py` 及对应测试差异。
- 本轮仅处理池伴随文件无关坏旧条目和可选池协议漏报/降版对普通未绑定请求的误拦。共享入口保持开发前 `fc986626a` 的头正文原字符串一致性规则。
- 性能优化草稿已撤回。Git 操作沿精确计划授权门禁执行，先前因分工调整取消的计划保持取消。
