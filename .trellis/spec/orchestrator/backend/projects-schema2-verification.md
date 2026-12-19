---
applies_to: [services/orchestrator/project*.py]
triggers: [schema 2测试, schema 2错误矩阵]
---

# 内容 Schema 2 错误矩阵、场景与验证

> 承接 [projects-schema2-execution.md](./projects-schema2-execution.md#scenario-内容-schema-2-的真实项目多场景任务与-policy-3) 的校验与必需测试。

### 4. Validation & Error Matrix

| 条件 | 结果与边界 |
| --- | --- |
| 新内容省略预算／显式合法预算 | 依内容选择600等新默认／按原值冻结；不能被DTO旧1800覆盖。bool/string/float/null预算与未知字段拒绝。 |
| 旧内容提交新专用预算或入口字段 | 明确拒绝；旧无schema／policy2语义保留。 |
| 当前catalog损坏，历史release完整 | catalog／新建503，历史批次／回答／文件仍按固定release可读。 |
| 缺依赖、跨场景依赖、环、code引用非modify | 内容准入拒绝；未选分支不计本次必要任务分母。 |
| code依赖无接受作业／父链不一致／交接replacing | 保留现场并受阻，不以当前cwd或相同摘要猜测继承／合并。 |
| 候选完整但未严格释放、评审未释放 | 保持等待，不能接受、重问或开始相冲突执行；容量1也不持候选holder等待评审。 |
| 已有CLI／有效交接时的评审准入，或待评审时普通CLI认领 | admission等待且blocked=false／RuntimeBusy，不把竞争标为业务失败；已认领作业可完成。 |
| 固定CLI停止未确认、未知运行评审或原配额／代次冲突 | 不创建下一私有评审或恢复CLI，保留占用与持久意图。 |
| 交接记录丢失且固定CLI仍停止 | ValueError，保留执行记录；不能假报恢复或释放。 |
| 完整候选／评审输出后quota或重启 | 只续收口与验收，保留Run中断事实，不重复模型输入或计量。 |
| 新source未许可／许可后尾段不明 | 前者有持久证明可结算未投递；后者保留预留并受阻，不盲给新预算。 |
| 原生准备异常／业务断言或已进入业务后的超时 | error／failed，前者本地有限重试，后者可用有限业务修正。 |
| suite 模块／相对路径不匹配、实现或父目录链接、候选错导入安装库 | 拒绝回归；候选源码违规为 failed，不借环境重试接受。 |
| 冻结合同来源不符／Python或插件漂移／空节点或节点结果不符 | 拒绝；环境漂移须重新校准原版，候选不能靠删测试或退出码零通过。 |
| dotenv系统或外部venv／已有CLI入口；Tenacity缺失子合同、非法父节点或子项不匹配 | 拒绝；不覆盖未知入口，不以主项pass或XML汇总替代子项证明。 |
| nose2函数用例遗漏／框架漂移、包内测试被改、补充doctest或收集skip合同缺失／变化 | 拒绝；必须沿原入口完整校准，不能靠换发现器或少跑节点通过。 |
| 固定工具SHA不符、源码别名目标越界、公开夹具多文件／改字节／换链接 | 拒绝；不借精确原件例外放入其他工具、配置或构建产物。 |
| 官方双模式缺一轮／扩展来源或接线不符；重复doctest身份或冻结原始XPASS变化 | 拒绝；不能折叠次数、缺失节点或让新XPASS借原版例外进入。 |
| 额外C实现缺失／链接／越界，原生模块实为Python文件，离线库跨目录或SHA不符 | 拒绝；只允许固定构建控制、真实本次扩展及精确只读库清单。 |
| Pendulum固定时区别名变化、内部目标缺失或沿链接越界 | 拒绝；只在私有测试树恢复已核相对链接，正式快照不创建链接。 |
| 大集合子项缺失、摘要／数量／重复次数／结果不符，完整私有见证或控制器被改写 | 拒绝；不得用摘要表示规避全量检查或提高JSON／日志上限。 |
| Dateutil已核CRLF检出／未知修改或链接 | 前者只在交付副本恢复已核blob，后者拒绝且预检失败不写任何文件；不能通用换行归一化或改上游属性。 |
| 评审实际模型不一致／格式或身份错误 | 评审error，最多一次错误重评，不算业务失败；合法uncertain直接blocked。 |
| 次数或累计预算先到上限 | exhausted／最终failed或评测blocked，独立任务继续，真实后继依赖受阻。 |
| 停止、旧generation、非最新作业迟到结果 | 留历史不接受；认证／真正严格清理失败沿原强门禁阻断批次。 |
| artifact跨实例、非清单path、对象摘要不符 | 拒绝读取或接受，不回退到当前目录；预览最多65536字节。 |

### 5. Scenarios and Examples

- 正常：创建 `{"account_id":1,"project_keys":["python-frontmatter"],"scenario_entries":{"python-frontmatter":{"FM-S02":"diagnose_only"}}}`，服务端生成policy3和600秒默认；FM-S02按diagnose_only入口选择任务，其余场景使用默认入口。正确无BUG／信息不足／方案可通过而不增加代码checkpoint。
- 恢复：前两任务passed、第三任务半途timeout时，旧Run保持timeout，新Run复用第三任务session与半成品，消耗原剩余任务预算；若回答已封存则只续原验收，不新建一次业务询问。
- 串行正常：1536m RAM＋2048m额外swap的新登录保存同环境；network256m／sender128m保持，固定CLI为Memory1152m／MemorySwap3200m。停止CLI后评审使用1152m／1152m，评审停净后恢复原CLI；旧预留CLI640m仍保持原限制。
- 错误用法：只在画像检查前看一次交接标记，随后无锁调用探针和claim，评审可插入停机产生Docker409。正确处理：状态检查、画像exec及认领共同持环境锁，忙碌沿RuntimeBusy重排队；不要靠吞掉409掩盖竞争。
- 代码依赖边界：A接受为作业10、B接受为作业11；以后另一作业把源码回退成A相同字节，不能因此声称B与该回退分支有共同接受父链。使用parent_code_job_id逐作业追溯，无共同链则受阻。
- 错误用法：配置execution_model为空便让评审使用当前全局默认，或给review另开供应商调用；正确做法是沿原Scheduler，冻结候选实际message.model并在review原生日志再次核对。
- 错误用法：CLI success、问答passed或批次completed都算代码成功；正确做法是分别显示执行、任务、代码接受及收口分布。固定测试／模拟CLI通过不计真实模型完成数。
- 正常与边界：TinyDB 的两个修改位于不同场景，分别从原版开始；Jinja M02 声明本场景 M01 的 code 依赖，必须承接真实已接受作业。37 个唯一任务的默认与分支试跑可形成66条路径、10次接受，仍只计37任务与6个唯一修改目标。
- 错误用法：把 `<repo>/src/jinja2` 当模块名或使用已安装的 Jinja 代替候选。正确配置模块 `jinja2` 与相对导入根 `src`，并以实际 `__file__` 和完整节点合同核对；只读咨询没有候选文件时，移除不适用的候选证据 flag，保留可由公开资料支持的规则。
- 正常与边界：第二批50唯一任务形成114路径／16次接受，仍只计8唯一修改；八修改从各场景原版独立开始，只有TK-P01真实消费TK-D02的answer。四仓D01按实际请求披露，材料不足合法结案；不能把澄清或分支另计任务。
- 错误用法：Tenacity的200汇总当200主节点，或source收账三重叠直接当三个holder。正确做法是185主项＋15真实子项分别核合同，并按实际工作、严格清理和门禁证据说明并发口径及事件留存限制。
- 正常与边界：第一阶段30仓新增244唯一任务，其中9修改；15批mock会重复覆盖入口与分支，重复路径和代码接受次数不增加任务数。完整Git／Docker导出11374文件一致，原3069文件字节及执行位保持；证据见本阶段`research/delivery-first-thirty.json`，不代表真实模型或生产上线。
- 正常与边界：第二阶段30仓新增192唯一任务、8修改，15批mock覆盖562路径／22次接受，仍只计192任务／8唯一修改。完整原生98,924主执行分别为98,459通过、400 skip、64 xfail及1原始XPASS，doctest已含、subtest和收集skip另列。正式22,623文件在Git导出沿生产恢复后与Docker COPY一致，旧11,373文件保持；原始Git检出两份Dateutil CRLF差异明确记录，不代表真实模型或部署完成。
- 正常与边界：第三阶段30仓新增183唯一任务、3修改，15组mock为567路径，其中18条是既有Arrow控制重跑，新增任务路径549条；9次代码接受仍只计3个修改目标。完整原生85820主项为77533通过、6537原skip、1750原xfail，24183子项另列。32188文件经同生产恢复及Docker COPY核字节／权限一致，旧22622文件保持；8960项页面检查和494截图只证明本地模拟机制。
- 错误用法：把SQLGlot的摘要头三个字段当成三个子项，或删除重复context压缩合同。正确做法：1500主项与21780子项分别核实，完整原始观察私有归档，按固定规则对全部记录计算SHA；三组产品链真实回归均须匹配同一合同。
- 错误用法：Dpath以unittest发现得到少量类用例便报完整通过，或将PETL的12个收集skip混入923主项。正确做法是实际nose2完整79项；PETL分别记录923主项与12收集skip，JUnit为935元素。数值只适用于冻结提交与当前环境。

### 6. Tests Required

- 内容／历史／DTO：`test_project_scenario_content.py` 覆盖可变任务、非紧邻DAG、入口可达、隐藏投影、wheel损坏／链接、注册复开摘要、坏catalog历史可读、新600／旧1800默认及显式值／非法null；旧schema夹具回归保留。
- 语言修正：穷举正式首问、分支、材料说明、rubric 与运行时提示，核对英文语义及原授权／验收约束；比较修正前后的中文 `summary(include_steps=True)` 完全相等，新旧内容分别 install／复开仍按各自摘要读取。seed、固定业务输入、原生检查和 wheel 字节保持不变；Unicode 测试夹具与证据原文不作为必须翻译的正式指令。
- 状态／恢复／父链：`test_project_scenarios.py` 覆盖实际消费认领、澄清不加attempt、3次上限、工作高水位／崩溃预留、review三层预算、候选与review严格释放、完整输出quota／重启只续验收、迟到结果、文件交付进review包、局部轮换／分支激活、代码依赖恢复与不兼容／相同字节回退分支、实际模型漂移不扣业务修正。
- 协议／用量／私有运行：`test_project_evaluation.py` 覆盖严格单JSON／错误身份／重复项／未知证据／程序失败不能被pass覆盖、合法uncertain、显式candidate证据许可及缓存字段去重／未知；`test_project_review_runtime.py` 覆盖owner刷新身份、创建／停净／缺失／孤儿、清理失败保留holder及资源份额；`test_project_native_verifier.py` 覆盖准备阶段error、业务exit80为failed、清理前不放slot、合法等价程序提取。
- 串行回归：`test_project_review_runtime.py` 核普通／旧布局不改限额、停止／恢复／退租失败、缺记录及错误代次、同账号竞争与不同账号独立；`test_review_cannot_stop_cli_between_profile_check_and_claim` 固定检查窗口交错，旧实现409、修复后竞争者RuntimeBusy且安装不占环境锁。`test_project_scenarios.py` 核跨活动批次优先及paused／旧代排除。
- 实际Docker：`run_local_verification.py --manifest <隔离验证清单> --project-scenarios-only --scenario-capacity 1 --scenario-failures` 与容量2的 `--scenario-browser` 核新登录同环境、三阶段预算、无候选／评审重叠、私有挂载及原API流。`--scenario-recovery-only` 核真实画像探针与认领竞争、running/exited/missing恢复及缺交接记录阻断；real_model_calls=0，真实OAuth／模型闭环留到部署后独立验收。
- 原生内容：`python3 scripts/validate-project-library.py` 仅静态摘要／当前100-426-726；`scripts/validate-project-scenarios.py --project <key> --task <key> --image <隔离账号镜像>` 真实业务，按需 `--candidate/--answer/--entry/--branch/--expect failed`；`--regression-only` 或 `--with-regression` 使用独立回归资源。保留适用工程目标的原版失败／参考通过／错误候选拒绝、原生完整集合与skip/xfail证据，不用宿主旧基线替代。
- 套件适配：`test_project_native_regression.NativeRegressionTests` 断言 src 叠加恢复原测试／配置、新 pytest hook 拒绝、旧默认不变、父链接与非法路径／模块拒绝、安装库错导入拒绝。目标镜像实际冻结并执行全部节点，再对每个参考候选跑完整适用回归；首批新增原版集合为228／911／81，数字是首批实测记录，不作为后续套件的通用硬编码。
- 第二批适配：同测试类核dotenv受控src／0755入口与退出清理、拒覆盖／系统venv；子测试保留重复context和失败、未知父节点／非call／未序列化值拒绝。当前镜像四仓完整集合为288、1203、1513（1497通过／16冻结skip）、185主项＋15子项，逐参考完整核对；数值是实测，不能硬抄为未来版本通用分母。Git／Docker导出另核来源全集／双SHA、原执行位和link blob表示，私有mount比较核host路径双向重叠。
- 第一阶段适配：同测试类31项覆盖单文件、包内冻结测试、真实unittest／nose2、重复／跳过／失败子项、补充doctest、动态文档描述符、收集skip、离线工具及元数据清理／拒绝边界。当时136项`test_project_*.py`与28项`deploy/v3/test_manage.py`通过；后者核真实上游夹具及未知文件／改字节／链接拒绝。逐仓30原生合同、268业务／回归收据和15批实际产品链审计独立保存；不把本地单测替代镜像内完整原生与业务验收。
- 第二阶段适配：当前原生适配39项、`test_project_*.py`144项、部署30项分别通过。核官方C／Python模式、参数身份、元数据顺序／命令绑定与清理、目录收集skip、重复doctest和唯一原版XPASS拒绝边界；部署核公开.env精确列表及已核CRLF恢复、幂等、模式不变、未知修改／父链接拒绝和预检不部分写入。三十仓204业务／候选路径与15批产品链独立保存；Git证据明确恢复前后口径，沿同生产函数后再核完整Docker交付。
- 第三阶段适配：同类48项包含候选C源码、只读docstring、真实扩展后缀、受控私有链接、库目录绑定、进程池默认值／恢复和大集合完整性拒绝边界；153项项目单测（含该48项）、30项部署测试及最终目录单项回归分别留证。六项审计适配测试基于真实SQLGlot产品结果，拒绝错误数量／SHA／匹配证明、原件／控制器篡改和链接，并核冻结输入文件全集及字节不被写入。完整30仓主集合、170业务控制和15组真实产品链原件独立保存，不以单测代替原生或产品验收。
- 内容评审协议：逐任务及必要披露／无材料路径构造真实 `review_package` 并执行 `parse_review`，核证据标识与候选文件存在性；隐藏具体事实只有实际消费后可用于相应结论。模拟对账同时统计唯一码、路径、披露消费、业务尝试和接受父链，不能把分支或补充材料当作独立任务。
- Git 交付：`git check-attr text`核对冻结数据`unset`、普通代码保持原规则；`git check-ignore`核精确上游例外与本地工具文件仍忽略。被通用规则忽略的其他上游原件，仅在固定Git来源、逐文件SHA／执行位证明后列出精确force-add路径，不宽泛放开目录。用`git checkout-index`导出拟提交内容并按上文同生产函数精确恢复，分别留存恢复前后事实；核文件全集、逐文件字节／执行位及catalog摘要，再沿正式快照过滤器与Docker忽略文件实际COPY核相同集合；工作区摘要不能替代导出证据。
- 真实调度与UI：`deploy/flower2api/run_local_verification.py --manifest <隔离清单> --project-scenarios-only --scenario-capacity 1`，另测容量2；需要UI与失败恢复时加现有 `--scenario-browser`／`--scenario-failures`。核原Scheduler／driver／SQLite、holder容量、私有挂载与AT-only、超时半成品、仅续验收及页面状态／预算／用量对账；模拟CLI证据明确real_model_calls=0。旧project-iterations／project-scheduling、quota／window及普通题库适用回归继续保留。


