# Design — AGY 账号级自动压缩阈值

## 数据流

```
管理页 Accounts.vue
  → PUT /admin/accounts/{id} { agy_auto_compact_override }
  → gateway accounts.agy_auto_compact_override（TEXT，'' = 原厂默认）
  → 选中账号后，绑定含 agy_auto_compact_protocol=1 时写入 V2 私有信封 auto_compact_override
  → account-sender 透传给 tui_supervisor
  → 监督器：复用热进程前比较阈值；起新进程时把阈值交给 Conversation/Terminal
  → AGY TUI 子进程环境 AGY_CLI_AUTO_COMPACT_OVERRIDE=<值>
```

## 边界与合同

### 1. 取值与校验（网关、监督器两侧同一规则）

- 空字符串：不设置环境变量，使用 AGY 原厂阈值。
- 正整数 token 数：`^[1-9][0-9]{0,7}$`。
- 简写：`^[0-9]+(\.[0-9]+)?[KM]$`（保存时统一为大写），数值大于 0。
- 百分比：`^([1-9][0-9]?|100)%$`。
- 网关保存时校验并规范化；监督器收到不合规值按发送前输入错误拒绝，不起进程。
- 超过模型上下文窗口的绝对值：断网回环用真实 AGY 1.5.20 以 `5M` 启动 V2 进程并正常应答，网关不另设上限，页面说明「最高为模型上下文上限」。

### 2. 网关

- SQLite 迁移 `gateway.agy-auto-compact.<下一个序号>`，并同步 PostgreSQL 初始化与 `database-migration-registry.json`；列定义 `agy_auto_compact_override TEXT NOT NULL DEFAULT ''`。
- 账号模型、列表、详情增加字段；创建缺省为空，局部更新省略时保留；非 AGY 账号提交非空值受控拒绝。照 `agy_progress_prompt` 的读写路径实现（`account_store.rs:381`、`:537`、`:590`、`:737`）。
- `runtime_transport.rs` 绑定增加 `agy_auto_compact_protocol: u32`（缺省 0）。准备传输时，能力位为 1、后端为 `agy_tui` 且账号值非空才在 `PreparedTransport` 冻结阈值；只有生成请求把它写入 `AgySubmission.auto_compact_override`，否则省略，保持旧发送器和旧内核兼容。发送器把字段透传为监督器提交的 `auto_compact_override`。
- 信封结构若有 `deny_unknown_fields`，新字段使用 `#[serde(default, skip_serializing_if = ...)]`，确保省略时序列化结果与现状逐字节一致。

### 3. 编排器

- 账号镜像标签 `vibebench.agy-auto-compact-protocol=1`、V2 后端，且已选内核清单含 `auto_compact.py`（编排器只能读清单文件名，不能导入内核模块，沿 `progress_prompt.py`、`tui_stream.py` 的做法）时，绑定写入 `agy_auto_compact_protocol=1`。位置在 `agy_request_backend` 之后（`agy_environment.py`）。

### 4. 1.5.20 V2 内核

- 新模块 `auto_compact.py`：`ENVIRONMENT` 常量与 `normalize(value)`，非规范值抛 `invalid_auto_compact_override`；同时作为内核能力文件。`interactive.AUTO_COMPACT = True` 供监督器判断会话所用内核是否支持。
- `Terminal.__init__`：新增可选参数 `compact`，非空时写入 `env['AGY_CLI_AUTO_COMPACT_OVERRIDE']`。
- `Conversation.__init__` 与 `_resume_seed()`：保存并传递 `compact`，使冷导入二次进程和分叉进程使用同一值；`Conversation` 记录 `self.compact` 供复用判定。
- `tui_supervisor.py` 复用判定（`:1554-1561`）：
  - `reusable` 增加条件 `getattr(retained.actor, 'compact', '') == requested`。
  - `required_actor` 存在时，阈值差异**不计入** `reusable`，原进程继续完成工具回填；该轮结束放回空闲表后，下一轮自然按新值换进程。这样避免改阈值导致 409。
  - 因阈值差异关闭旧进程时，在本轮诊断写入 `compact_restart=true`。
- 换进程沿现有 `previous` → `--resume` 路径，不引入新的接续方式；会话 ID、`session.json` 坐标和工具归属不变。
- 诊断：`tui_diagnostic`（或现有尝试诊断上下文）增加 `auto_compact_override`（实际值或空）与 `compact_restart`。

### 5. 管理页

- AGY 账号编辑区新增「自动压缩阈值」输入框：占位提示「留空 = AGY 默认（新模型约 512K）」，示例 `700000 / 800K / 90%`；前端做同一正则校验，提交前规范化大小写。
- 账号卡片或详情回读当前值；非 AGY 账号不显示。

## 兼容与回滚

- 旧账号镜像或旧内核：无能力位 → 信封省略字段 → 行为与现状一致。
- 新网关 + 旧发送器：字段被省略，不触发 `deny_unknown_fields`。
- 回滚：清空账号值即恢复原厂行为；代码回滚时迁移列保留但不再读取，无数据风险。

## 取舍

- **惰性换进程 vs 保存即重启**：采用「下一轮请求时发现阈值不同即换进程」。对用户而言下一轮就是新值，与保存即重启的效果相同；不需要新增从管理端到账号内监督器的控制通道，也不会一次性重启该账号所有空闲进程。代价是改值后的第一轮多一次进程启动与 `--resume` 的时间。
- **不冻结在会话中**：阈值不影响历史一致性校验，与系统提示词不同，无需像 `effective_progress_prompt` 那样冻结。
