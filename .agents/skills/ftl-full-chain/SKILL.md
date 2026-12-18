---
name: ftl-full-chain
description: "语言无关的 UI + API + DB 跨层端到端全链路行为实测（非单测、非纯前端测试）：环境自检与能力降级、三列表场景对齐、隔离优先基线、不可逆副作用门禁、偏差立停、部署滞后排查、尽力恢复与 `.trellis/spec/guides/e2e-playbook.md` diff 确认沉淀。触发：全链路测试、跑全链路、跨层验证、跑通端到端、真机验证、联调验证、跑场景测试、full chain、e2e 验证。"
---

# `ftl-full-chain` — UI + API + DB 跨层全链路实测

单测绿不代表跨层链路真通。本 Skill 以 **「场景 — 路径 — 期望」三列表** 为输入，联合 **UI 驱动 + HTTP 调用 + DB/存储断言** 做真进程、真接口、真数据的跨层交叉验证，并在结束后尽力恢复现场、以 diff 形式沉淀可复用的项目 Playbook。

> **职责边界**：用于功能端到端验收、PR 前 UAT 与单测覆盖不到的跨层流程；静态代码审查/单测/规范校验请用 `ftl-check` 或 `ftl-red-team`。

---

## 项目 Playbook（按需沉淀，永不预生成空模板）

固定路径：`.trellis/spec/guides/e2e-playbook.md`（属于 `.trellis/spec/` 白名单，框架升级零触碰）。

- **只收录跨任务可复用的环境常量**：前端/后端 URL 模板、Auth Header 模板与 token 存储位置（`localStorage`/`sessionStorage`/cookie 键名，**严禁写真实生产凭据**）、可用/禁碰测试数据指纹、核心业务表/审计表/幂等表名、不可逆副作用清单、常用数据重置方式。
- **严禁塞入 Playbook 的内容**：任务级一次性测试场景表、本次新建的临时 ID、某条 PRD 推导出的临时断言（这些留在任务目录或对话汇报里）。

---

## 能力矩阵（Step 0 自检与透明降级）

| 能力 | 首选工具 | 备选 | 不可用时降级（绝不静默跳过） |
| --- | --- | --- | --- |
| UI 驱动 | Playwright MCP（`browser_*`） | Playwright / Puppeteer CLI | 让用户在浏览器手点并贴回观察到的文案/状态 |
| HTTP 调用 | `curl` | HTTPie / Node `fetch` | 让用户手调并粘贴响应 |
| DB / 存储断言 | 数据库 MCP（MySQL/PG/SQLite 等） | `mysql` / `psql` / `sqlite3` CLI / 项目只读接口 | 明确标注降级为 UI + API 断言，或请用户手查 |
| 抓 Auth / 真实 Header | `browser_network_requests` / `browser_evaluate` | DevTools Network 复制 | 请用户登录并粘贴 token / 请求头 |

缺关键能力时，在 Step 0 明确告知缺失项与降级方案，由用户选「安装 / 降级跑 / 跳过对应场景」，绝不假装覆盖。

---

## 执行步骤

### Step 0：环境自检 + 加载 Playbook + 获取登录态
1. 若 `.trellis/spec/guides/e2e-playbook.md` 存在，先读取复用；不存在则探测项目启动脚本、`.env.example`、`docker-compose*` 或健康端点。
2. 逐项检查当前可用工具（能力矩阵）与目标服务进程是否在线。
3. 获取有效登录态与真实 XHR Header（401 多半是缺自定义 header，而非业务 Bug）；过程中发现的新常量暂存进「待沉淀缓存」，留待 Step 5.5 确认。

### Step 1：构造 / 对齐「场景 — 路径 — 期望」三列表
- 用户已给出场景表时直接沿用；否则从任务 `prd.md` / 改动范围列出**所有可端到端验证的候选场景**（功能目标、验收标准、边界校验、UI Toast/弹窗/权限隐藏、跨层写库、异步副作用），**不以“成本高/静态已验”擅自提前裁掉**。
- 输出场景表（附建议分级：必跑 / 可选 / 可跳过），**等用户圈选后再执行**：

| 场景 ID | 路径类型 | 操作 | 明确可观察期望 |
| --- | --- | --- | --- |
| S1 | UI | 打开页 X → 点击 Y → 填写 Z | 出现精确 Toast/状态文案 A |
| S2 | API+DB | `POST /api/...` `{...}` | HTTP 200 & `code=0`，DB 字段从 X 变 Y + 审计表新增记录 |
| S3 | 跨层 | UI 触发 → 后端副作用 → DB/回读对账 | UI / API / 存储三层一致 |

每条期望必须有**可观察信号**（精确文案、状态码、字段值），拒绝“应该正常”“大致可用”。

### Step 2：测试数据隔离 + 基线快照 + 不可逆副作用门禁
隔离优先级（事前隔离永远优于事后打扫）：
1. 独立测试租户 / 专用新建数据；
2. 数据库事务 savepoint / rollback 或独立测试库；
3. 环境快照恢复；
4. 共享数据 + 精确记录 Before 基线与回滚值（底线）。

**执行前必检「不可逆副作用清单」**：若场景会触发以下任一动作，**必须先告知用户并获得明确允许**，未确认绝不执行：
- 发送外部通知（邮件 / 飞书 / 企微 / Slack / Webhook）；
- 投递被下游消费的 MQ / 事件总线；
- 写入不可删流水 / 账务 / 审计 / 上链记录；
- 调用第三方付费或限额 API（短信 / 支付 / 外部鉴权）；
- 污染带长 TTL 的共享上游缓存或生产日志库。

### Step 3：逐场景跨层执行
按顺序执行，每条记录：`Path`、`Pre`（基线）、`Act`、`Expect`、`Result`（✅/❌ + 实测证据）、`Restore`。

**高频 UI / API 实战细节**：
- **抓瞬时 Toast（2~3 秒即消失）**：切忌 `sleep + screenshot`，先注入 `MutationObserver` 再触发点击：
  ```js
  window.__toasts = [];
  new MutationObserver(() => {
    for (const el of document.querySelectorAll('*')) {
      const t = el.textContent?.trim() || '';
      if (t.includes('<关键字>') && t.length < 200 && el.children.length < 3) {
        if (!window.__toasts.includes(t)) window.__toasts.push(t);
      }
    }
  }).observe(document.body, { childList: true, subtree: true });
  ```
- **聚焦敏感输入框（下拉 / autocomplete）**：先 `click` 聚焦再 `type`，避免 `fill` 绕过 focus/input 事件。
- **幂等键防假绿**：重复验证写接口时使用全新的业务键 / 幂等键，避免命中旧幂等记录返回 `200` 却未执行新逻辑。
- **单条 DB 写语句**：拆成独立语句执行，不要塞进 multi-statement string。

### Step 4：发现偏差立即暂停 + 排查部署滞后
出现 ❌ 偏差时**立刻暂停后续依赖场景**（一条失败可能说明环境或公共假设已失效），按以下顺序排查：
1. **先排部署/缓存滞后，再怀疑代码**：
   - **Java / JVM**：对比进程启动时间与 class/jar `mtime`，用 `javap -c -p` 核字节码；JRebel/DevTools 对 lambda 热重载常失效，需 Rebuild 或重启；
   - **Node / 前端（Vite / Webpack / Next）**：强刷缓存（`Ctrl/Cmd+Shift+R`），看 Network bundle hash 是否变化，排查 Service Worker 缓存；
   - **Go / Python / 容器**：查二进制构建信息（`go version -m`）、gunicorn/uWSGI worker 重载、健康端点版本号（`/version`、`/health`）或容器镜像 tag 与 `AGE`。
2. 明确给出真实观测值 vs 期望值、已排查的环境因素与下一步建议（修代码 / 重建部署 / 换数据 / 调场景）。

### Step 5：尽力恢复现场 + 并发防误覆写
- 用 Step 2 记录的 Before 基线逐条恢复测试数据，**执行 `UPDATE` 前先比对当前值是否仍等于测试写入值**（防并发场景覆盖他人新改动），恢复后再回查确认；
- 若存在触发器 / 异步 outbox / 不可逆外部副作用，在最终报告中显式列出需人工善后的项。

### Step 5.5：Playbook 沉淀（diff 预览确认，默认不静默改写）
若本次探测到新环境常量或与现有 `.trellis/spec/guides/e2e-playbook.md` 有差异，先展示四栏预览：
- **➕ 新增**：Playbook 尚无的可复用常量；
- **✏️ 变更**：Playbook 已有但与本次实测不一致（附原因）；
- **⚠️ 冲突**：疑似环境差异，默认不覆盖，交用户裁决；
- **⏸️ 保持不变**：已核对一致项。

**必须等用户确认后才落盘**（支持全部接受 / 部分勾选 / 跳过；无新发现时静默跳过本步）。

### Step 6：汇总真实证据报告
输出结构化汇总：场景结果表（ID / 路径 / 期望 / ✅或❌ + 证据）、覆盖统计（通过 / 失败 / 跳过及降级说明）、数据恢复与不可逆影响清单、Playbook 同步结果、建议下一步。

---

## 反模式（必须避免）
- ❌ 只看浏览器截图就下结论（文案可能已消失或被遮罩挡住，必须文本快照/DOM 断言）；
- ❌ UI 变绿就不查 DB，或只查 DB 不验前端交互；
- ❌ 跳过 Step 0 自检与不可逆副作用清单直接动手；
- ❌ 出现明显 ❌ 还硬把剩下 10 条全跑完再总结；
- ❌ 把一次性任务 ID、真实生产密钥或临时用例写进 `e2e-playbook.md`；
- ❌ 没拿到工具或没执行某层，却在报告里含糊写“已验证通过”。
