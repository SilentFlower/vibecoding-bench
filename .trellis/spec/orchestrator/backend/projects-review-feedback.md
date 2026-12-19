---
applies_to: [services/orchestrator/project*.py]
triggers: [验收反馈, 自动复验, 观察器]
---

# 验收反馈与自动复验契约

## Scenario: 验收反馈与自动复验

### 1. Scope / Trigger

- 修改 `ProjectVerifier`、`ProjectsVerification`、`ProjectsService` 的验收归属、失败反馈、返工与恢复，以及 Pi 工具收尾时适用；项目和工程养号共用机制。
- 新增或修改任一独立业务观察器、复核“公开测试通过但 business=false”或同一候选重复失败时，先按下方跨项目规则归因，再决定修候选、修验收器或处理环境。
- 修改原生子测试/跳过记录比较、默认 repr 归一化或冻结报告预算时，同样按本节保留来源、真实结果与完整原始证据。

### 2. Signatures

```text
projects_verification_holds / warmup_projects_verification_holds(
  work_id TEXT PRIMARY KEY, retry_at REAL DEFAULT 0,
  deferrals INTEGER DEFAULT 0, timeout_turns INTEGER DEFAULT 0,
  last_deferred_at REAL DEFAULT 0, reason TEXT)
projects_work.status += deferred
project_submit -> {status: deferred, round_complete: true, work_id, retry_at,
                   deferrals, reason, submission_id, verification}
GET /api/projects、GET /api/accounts/warmup/pi:
  agents[].deferred_objectives = [{work_id,project_key,objective_id,retry_at,reason}]
  agents[].progress.deferred = integer
  agents[].work.verification_correction = optional string
failure_facts[] = {phase, reason, test_id?, exception_type?, required_percent?, actual_percent?}
attrs 受信业务输出 = {candidate_import: bool, business: bool, feedback_codes: list[str]}
_native_contract_observer_adapter(source: bytes, specification: dict) -> tuple[bytes, dict | None]
native_subtests_match(project: str, actual: object, expected: object) -> bool
native_skips_match(actual: object, expected: object) -> bool
native_metadata_facts(project: str, actual: dict, contract: dict) -> list[dict]
ProjectsVerification._business_feedback(report: dict) -> list[str]
parse_review(raw: str, package: dict) -> dict
ProjectsVerification._review(work: dict, directory: Path, package: dict, cancel) -> dict
runtime_adapter = {name, scope, original_runner_sha256, effective_runner_sha256,
                   preserves_frozen_contract, metadata_policy_sha256?, ...}
```

### 3. Contracts

**跨项目归因与修正规则**：

1. **每个拒绝条件必须能追溯到公开要求。** 以原 work 的公开任务、材料、已确认澄清和兼容承诺为依据；参考补丁和私有断言用于验证这些要求，不能反过来追加唯一实现方式。异常子类、布尔真值、编号起点、空白和输出表示等未约定细节，按可观察业务含义判断；合同明确承诺的原对象身份、顺序、不变性和错误传播仍须精确验证。Chardet 的错误表示可兼容，attrs 明确要求的原异常对象身份不能因此改成字符串。
2. **先固定事实，再决定谁需要修复。** 核对原 work/submission、候选摘要、冻结公开合同、实际观察器与 Python/离线依赖；区分授权范围失败、真实业务失败、原生/历史回归失败、验收器自身误判和基础设施错误。公开示例全通过只是调查线索，不能单独证明候选正确；`business=false` 或汇总失败数也不能单独证明候选有错。
3. **观察器本身也要有反例。** 同一修正版须同时覆盖原版明确不满足、参考实现满足、符合公开合同的替代实现满足、真实功能错误仍失败。按行为拆分检查，用独立输入、实例和计数；不要让检查器的重复调用、一次性迭代器消费或辅助检查异常污染其它结论。每个被容忍的差异都要有一项邻近的真实错误反例，不能用全局宽松比较替代具体合同判断。
4. **失败必须给出可行动事实。** 独立报告业务、原生回归、历史目标和辅助检查阶段；经来源核对后将固定 `feedback_codes` 或有界 `failure_facts` 映射到公开行为说明。反馈应说明哪项行为未满足，不能只返回 `business=false` 或总失败数，也不能把私有断言、原始日志及异常正文交给模型猜测。
5. **冻结纠错复用已有受信路径。** 先保存旧字节证据，只有脚本、参数、路径、严格 expected 和已知 SHA256 匹配才使用控制端临时可信副本；记录 `runtime_adapter` 的原始/实际摘要，不原地改历史合同或结果，不因同名脚本就自动替换。未来内容与可信副本同步；格式兼容不改变严格布尔、来源证明和诊断白名单协议。
6. **修规则时同时处理反馈污染。** 旧误判可能已经让 Pi/Claude 猜测时区、路径、覆盖率或增加 `pragma: no cover`。复核这些改动是否有真实需求依据，追加 `verification_correction` 说明已核实事实；首次纠错隔离旧 Pi 推理，保留原 Claude session/workspace、历史和累计耗时。重复提交、重启、缩短冷却或更换模型都不能修正错误规则；沿既有有界返工、暂存和冷却恢复，不借此取消身份、未知投递及严格释放门禁。
7. **验收执行版本与上线结果单独证明。** 用原冻结候选经过真实 `verify_native` 禁网入口验证业务、公开示例、完整原生回归和此前接受的能力，必要语义审查照常进行。发布后核对真正执行的后端/可信脚本摘要和 `runtime_adapter`，再走原提交验收链；源码已提交、CI 成功或仅更新 Pi 入口都不能证明线上验收器已加载修复。离线通过不直接写成线上 passed。

**已发生的误判与复用依据**：

| 案例 | 实际踩坑点 | 后续检查规则与证据入口 |
| --- | --- | --- |
| Schema / agate | 强制未约定的异常子类，并把 `min=None` 当作必然非法 | 使用明确不可比较的非法规则验证拒绝，兼容合同内的异常差异；`_native_schema_adapter`，提交 `ecc131dd` |
| 加权聚合 / agate | 要求 `(None, -3)` 报错，与“任一值为空先跳过”冲突；修复曾只更新 Pi 入口而未加载到验收后端 | 按公开的空值优先级构造独立负权重反例，发布后核对实际验收器；`_native_weighted_adapter`，提交 `3334b627`，执行版本排查见会话 `01a171a2-4a06-7fd1-9b5b-b4ece6f0d3ce` |
| Arrow | 空格式列表的合法 ValueError/ParserError 被当作失败，辅助覆盖检查又污染原测试 setup | 兼容已确认的异常范围，辅助边界与原生回归独立计数；`_native_arrow_adapter`、`test_project_arrow_adapter`，提交 `76e7c7e2` |
| attrs | 未公开的 `raise_errors=1` 严格 bool 要求，以及观察器重复调用污染一次执行计数 | 独立实例/计数检验公开验证语义；`project_attrs_observer.py`、`test_project_attrs_adapter`，提交 `13ee9685` |
| Babel | 对未定义的广泛零权重排除与具体正偏好冲突强制单一结果 | 接受两种符合公开合同的解释，同时单独拒绝违反明确通配符排除的实现；`project_locale_preferences_observer.py`，提交 `0e069d51` |
| Bibtexparser | 将保留首尾空白的正确页码归一化判错 | 比较约定的数字和双连字符，继续保护原值、对象及其它字段；`project_pages_observer.py`，提交 `0e069d51` |
| Chardet | 强制从一编号和字符串 TypeError，公开合同未规定；模型收到泛化失败后反复猜测 | 兼容合理编号和错误表示，分别检查惰性、策略、隔离与真实逐条检测；`project_chardet_batch_observer.py`、`test_project_contract_observers` |

上述案例的逐项摘要、允许的兼容范围和协议约束以下方适配器合同为准；不能把一个项目的例外推广到其它未核实目标。历史取舍可用 `trellis mem context <session-id> --grep <关键词>` 复核：自动收敛与反馈污染见 `01a17427-4031-7eb2-80c0-9bf18aeeb897`，真实通过率与合理差异见 `01a17838-7918-7600-a7a5-67fb05472e0e`。

- 历史唯一活动工作索引幂等迁移，排除 `passed/stopped/deferred`；SQL 名称在养号空间独立映射。待复验保留原 work、原冻结合同、源码、Claude session、原始 Pi 历史和累计用量，不产生通过证明。
- 共用 `parse_review` 允许单个完整 JSON 的 Markdown 代码块包装（无语言或 `json`，大小写兼容），但原始输出仍至多 64 KiB；不从前后说明、多个对象或多个代码块中猜选结论。判定项必须包含 `id/status/reason/evidence`，仅额外容忍与该项冻结规则同类型、同值的 `requirement/allow_candidate_evidence`，后者省略的默认值为 false；返回前移除这两个冗余字段。重复键、未知字段、身份摘要错配、缺项、非法证据及与程序事实矛盾仍拒绝，证据权限只读原包。
- `ProjectsVerification._review` 在同一 180 秒调用预算内最多首次加一次协议错误重评；只在 `parse_review` 抛出 `ValueError` 时重评。原包、候选和已通过程序报告保持，第二次仅领取单调时钟剩余量，并将相同剩余量传给 SDK 配置和 Python 运行时。合法 fail/uncertain 直接返回；SDK 传输失败、取消及预算用尽不增开格式重试。原始会话分别保存在提交私有目录 `private-review` 和 `private-review-retry-2`，各次真实用量独立去重，重评前发布 `review/attempt=2`；全部协议校验通过后才写 `private-review.json`。场景调度器继续使用其既有持久重评与分层预算，不叠加此 Pi 重试循环。
- 三次业务失败或同一候选连续两次失败后暂存；已持久提交参与计数，不因重启或换控制代次重置。基础设施错误仍先本地重验两次，失败后自动暂存；验证器抛错也须先确认严格释放。连续两轮指挥超时同样暂存，防止未提交而无限续跑。
- 第一次冷却六小时，再次十二小时，以后二十四小时；只在冷却后新尝试重新计算本段返工上限，历史与累计退避次数保留。冷却不占 CLI 或模型调用；到期按原计划及账号门禁自动恢复同一 work/session。
- 同一项目共享累计工作区；存在待复验修改时不开放该项目的其他目标，优先处理其他项目，防止半成品污染新需求。待复验仍计未完成，不满足前置，不触发养号完整工程池清零。全池无可执行项时自动等最早 retry_at，无需人工确认验收错误。
- 暂存前后复核控制代次、取消和未知输入，必须先严格释放，再同事务发布 deferred、冷却记录和审计事件。只有已通过或已安全暂存的真实提交返回 round_complete；SDK 保存真实工具结果后终止本轮，不能让模型伪造字段越过后端。人工停止待复验目标仍会转 stopped 并取消自动续做。
- 失败反馈只投影最多八项有界阶段、公开测试身份、异常类型或真实覆盖率数值，不透传 stdout、私有断言及异常正文；`_public_facts` 继续共享 12 KiB 体积预算。不能让模型猜测隐藏验收或用 pragma no cover、删测试换取通过。
- Arrow `expansion_regression.py` 仅精确 SHA256 版本可适配。辅助覆盖脚本的空格式列表允许 TypeError/ValueError（含 ParserError），其他错误类型仍要求 TypeError；新能力检查失败单列 feature_coverage，原冻结测试节点独立执行和比较。临时可信入口及只读辅助挂载记录前后摘要，不原地改写旧资产或降低覆盖率门槛。
- attrs 适配只接受 `script='verification/AT-VALIDATION-REPORT-DEV-observe.py'`、`args=[]`、`python_paths=['library/src']` 和严格 `expected={candidate_import:true,business:true}`。原观察器 SHA256 为 `304a4403f8a037da3e6a5c4eb0d125678fb725fe69580c6ce479a878d5304461`，修正版为 `b6a7f9f3156b449572499dcc742b8f856ea72520da76a16a205b4d69df705716`；仅这两个版本可以使用控制端同目录的 `project_attrs_observer.py`。受信程序与未来内容副本须字节相同，固定摘要复核后写临时入口，审计保留原始/实际摘要，不改冻结资产。
- attrs 按公开合同检查字段声明顺序、真实字段名/Attribute/原异常对象、每字段一次及普通 validate 首错兼容、字段不变、可选聚合、共享禁用、组合短路/一次迭代和 BaseException 原对象传播。不要求非 bool 的 `raise_errors` 必须抛 TypeError；不同调用使用独立输入和计数，避免检查器自身重放造成误判。
- attrs 诊断对象只允许上述三个键，两个结果字段必须为严格布尔。`feedback_codes` 仅允许 `attrs_report_order`、`attrs_report_identity`、`attrs_report_once`、`attrs_report_values`、`attrs_report_aggregate`、`attrs_report_disabled`、`attrs_report_composites`、`attrs_report_base_exception`，必须去重，且 `business == (not feedback_codes)`；拆出诊断后仍严格比较原 expected。其他未授权观察器不因此放宽输出协议。
- Babel `BA-PREFERENCES-DEV-observe.py` 只接受 `args=[]`、`python_paths=['library']`、严格双布尔 expected，原摘要 `c9470d69d118400e7042fe6f7ccb702d9d6a0107f656d5b7d2de72e2bf8bfe99` 或修正版摘要 `c387742407ebeb5cc5f6d0fae0180d4e60cb3ea2ed5975996116faa1f2b39015`。实际执行控制端 `project_locale_preferences_observer.py`，审计名 `babel-locale-preferences-contract-v1`。质量、同权顺序、别名、实际可用拼写、通配符排除、输入边界、一次物化和旧接口继续验证；`en;q=0, en-US;q=1, fr;q=0.1` 的未确定冲突允许前缀排除或更具体正偏好优先两种解释，不将其强制收窄为一个结果。
- Bibtexparser `BIBTEXPARSER-O03-DEV-observe.py` 只接受 `args=[]`、`python_paths=['library','app']`、严格双布尔 expected，原摘要 `8d95cce3afe191108213fe59aadef3449522f4a75c2039448d78623e509881e2` 或修正版摘要 `df64b50177e178ee88d2fd1fad08bf494725b071528e53c93ddd6dacc802fb60`。实际执行控制端 `project_pages_observer.py`，审计名 `bibtexparser-pages-contract-v1`。明确数字范围比较时容忍首尾空白，仍检查数字原文、双连字符、未知格式整体保持、首次原值、非原地修改、其它字段、幂等和默认解析栈。
- Chardet `CHARDET-O04-DEV-observe.py` 只接受 `args=[]`、`python_paths=['library','app']`、严格双布尔 expected，原摘要 `adcf87f9f11228e81eaf0d8ada307dea2673086530613f7c645f6961ade2dc37` 或修正版摘要 `888ee5787ffcba578725bcea8174bf6f9118c4fef75ea1d110d7209d7016cbab`。实际执行控制端 `project_chardet_batch_observer.py`，审计名 `chardet-batch-contract-v1`。公开合同未规定编号起点和错误表示，连续编号可从零或一开始，失败信息可为非空字符串、异常对象或包含错误事实的字典；不强制错误必须是字符串 `TypeError`。仍检查真实编码及选项、重复标识、顺序、创建/读取/关闭时的惰性、局部错误无成功结果、continue/stop/raise、后续输入保留、上游原异常传播、逐条独立真实检测和原始字节拒绝。
- 上述三类观察器与 attrs 使用相同的三键严格诊断协议：两个严格布尔、无额外键、类别不重复且 `business == (not feedback_codes)`。Babel 类别使用 `locale_preferences_` 前缀，后缀仅为 `api | quality | order | matching | exclusions | headers | once | legacy`；页码类别使用 `pages_` 前缀，后缀仅为 `api | ranges | unknown | original | immutable | fields | idempotent | default_stack`；批检测类别使用 `batch_` 前缀，后缀仅为 `api | results | order | laziness | errors | policies | upstream | detection`。类别按当前适配器分别校验，未知来源及控制端摘要不符返回验收环境 error，任意诊断或非法协议不能通过。未来项目内容使用控制端字节相同的副本，并同步公开合同、任务提示、说明与示例；不改写既有冻结内容。
- 公开业务反馈只映射受信枚举，不透传任意诊断字符串；递归只读取 `business/regression/previous_objectives[].report`，深度至多 5，每层历史目标至多 16，结果最多八项去重说明。具体反馈存在时替代泛化返工提示，原 `_public_facts` 的私有内容过滤和总预算继续生效。
- 已核实错误通过 `verification_correction` 事件追加事实，旧提交和原始记录留档；新纠错第一次隔离 Pi 旧推理，原 Claude 会话继续复用。该机制不自动绕过权限、身份、认证、未知输入或严格清理冲突。
- 原生完整列表子测试使用 `project_native_contract.py` 按父测试、阶段、上下文和结果比较多重集合，只忽略 ordinal 与枚举顺序；重复次数、缺项、多项和状态变化仍须拒绝，真实业务数组顺序仍由原测试及 `_same_json` 验证。已有不可逆摘要沿其原格式比较；原始子测试记录不改写。跳过清单只忽略顺序，保留身份、原因和重复次数。
- 默认 repr 地址只在已核 more-itertools、pyparsing、wrapt 的父测试与参数位置完整匹配后归一化，保留对象类型、函数名及其余字面；带引号的用户字符串、SQL 十六进制和未知位置不能全局替换。旧控制器通过精确原始 SHA 或可逆的唯一已准许片段变换核来源，汇总入口导入受信比较模块，插件工作进程不依赖该导入；输入根只读暂存模块并记录 `metadata_policy_sha256`。
- `WEBCOLORS-06-DEV` 与 `PYTHON-LIQUID-02-DEV` 分别使用受信 `project_palette_observer.py`、`project_versioned_loader_observer.py` 验证公开 Mapping 隔离/不可变行为及实际缓存命中/容量/LRU 淘汰，不要求 `_colors` 或 `_cache` 字段名。`BIBTEXPARSER-O02-DEV` 未知版本允许 ValueError/TypeError/LookupError，`CK-STABLE-WRITE-DEV` 软链接拒绝允许 ValueError/OSError；正常输出、原数据/文件/链接不变和临时文件清理继续检查，NameError/AttributeError 等开发错误不算合法拒绝。
- 上述四个观察器沿 `_CONTRACT_OBSERVERS` 核精确脚本、空 args、原 python_paths、严格双布尔 expected 及新旧 SHA，再执行同字节控制端/未来副本；使用既有三键诊断协议。类别前缀分别为 `palette_`、`versioned_loader_`、`bibliography_`、`stable_write_`，允许后缀以注册表枚举为准，公开说明由 `_business_feedback` 映射，不能透传任意字符串或错误正文。
- 原生回归结果预算为 `max(2 MiB, min(16 MiB, len(canonical_json(contract))*2+65536))`，日志为结果预算的两倍加 65536 字节，保留 Docker JSON 转义空间和准备证明；业务观察沿原 2 MiB 结果预算。可信回归报告超过预算返回环境 error，不能算候选功能失败。子测试差异提供固定原因及缺少/额外计数，不要求模型猜隐藏规则。

> 错误矩阵、场景示例与必需测试见 [projects-review-feedback-tests.md](./projects-review-feedback-tests.md)。
