---
applies_to: [services/orchestrator/project*.py, resources/project-library/**]
triggers: [verify_native, 原生套件布局, subtests, Git字节保真]
---

# 内容 Schema 2 原生验证、套件校准与字节保真

> 承接 [projects-schema2-execution.md](./projects-schema2-execution.md#scenario-内容-schema-2-的真实项目多场景任务与-policy-3) 的 `### 3. Contracts` 后半部分。

**原生验证**：`verify_native` 在同批account镜像、UID1000／network none／只读根／无账号凭据内执行；源码、baseline、offline、控制脚本与输入只读，临时运行树隔离。离线准备阶段证明与业务时限分开；pip使用`--no-index --no-deps --no-compile`，避免重复编译缓存占满受限tmpfs，不缩减实际依赖或测试。环境error只本地有限重试，不投递业务修正。工程回归从固定baseline恢复上游适用集合，核Python／插件／baseline与节点contract，业务通过后真实执行，不只检查声明或退出码0。新原生验证的并发名额覆盖容器清理；清理无法确认时保留阻断记录。内容复制、Docker忽略与源码快照须一致；Typer及Decouple固定公开.env、Docutils固定.log与target夹具按精确路径及文件／完整目录摘要保留，未知文件和链接仍拒绝，不放开其他环境文件或构建产物。

**原生套件布局与校准**：`SUITES.package` 是可导入模块名，`implementation_dir` 默认按模块点号转路径，`import_root` 默认为 `.`；两路径必须相对、无 `..`，实现路径只允许导入根拼接模块路径或对应`.py`单文件。Jinja 固定 `package=jinja2,implementation_dir=src/jinja2,import_root=src`；只叠加实际实现，拒绝实现及父目录链接，恢复baseline测试／配置并拒绝新增pytest控制声明。`test_roots`显式指定实现包内的固定测试与数据，候选不能替换PETL／Toolz／JSONschema／Cerberus包内验收。实际import必须落在受控测试树。新套件在目标镜像收集非空、无重复的真实节点并完整执行，冻结schema／project／baseline_digest／python／plugins／nodes；候选逐节点及结果精确匹配合同。旧三个suite保留原硬固定计数和默认布局。每个新增小批的私有回归副本与当时共享实现逐SHA一致，后续新增套件不原地升级此前已冻结的私有脚本。

**原生框架与补充入口**：`framework`缺省为pytest，Python-Markdown／Docutils／Icecream使用上游unittest发现，Dpath使用真实nose2发现、结果事件及官方JUnit插件；不能以unittest发现替代nose2的函数测试。冻结合同额外保存框架与原始skip原因，结果、导入来源、XML逐项核对，夹具异常与未知结果不能当通过。ConfigObj的`supplementary`分别执行上游脚本及模块doctest入口，保留原初始化、逐例source／want摘要、flags与结果，不能只调用testmod而漏掉脚本初始化。动态导出示例从隔离原版解析并恢复到候选；类方法写回底层函数，Toolz动态文档描述符只更新classval，保留实例行为。PETL的收集阶段skip单列`collection_skips`冻结身份／行号／原因；JUnit元素数等于主项加收集skip，不混为执行后的skip。

**固定工具、元数据与夹具**：Click离线less工具先核制品路径／SHA，再排他复制到本次独占venv；`distribution`只生成已核原版名称／版本的dist-info，`entry_points`与`license_expression`从冻结pyproject读取，不安装第二份候选实现，退出清理。Docutils的`cwd`为固定相对测试目录；`fixture_aliases`只把已核Git链接blob目标在私有运行树复制成普通数据，原seed保留目标文本。别名、目标、父目录越界或链接均拒绝；不能修改原生预期数据制造通过。

**第二阶段原生入口与元数据**：Simplejson沿官方`simplejson.tests._cibw_runner`执行C／纯Python两轮及index.rst；在本次`/work`私有树真实编译候选扩展，并逐例核编码、解码、扫描接线及扩展来源。节点仍恰为id／kind／outcome，身份以实际mode＋原始ID区分，`unittest_contexts`保留并精确比对；官方skip表只按身份排序，不改变其集合。Marshmallow的固定两项当前时间参数仅按原参数位置规范ID，原值另存`parameter_identities`；不改输入或时钟。Babel真实重复doctest节点按occurrence区分，原始身份／次数／父对象保留在`duplicate_identities`；目录收集skip仅允许已列目录且存在原conftest。sqlparse仅允许逐名冻结的原版非strict XPASS，身份增加、丢失、替换或新XPASS均拒绝，候选节点结果仍必须逐项匹配。

私有分发可从固定pyproject读取脚本／链接／描述；legacy Babel则显式冻结真实入口字典，不猜测不存在的`project`表。命令排他创建于独占venv，候选实现仍来自受控`.pth`；Summary／Author-email仅允许非空单行白名单值，Project-URL保留原声明顺序。Tk共享库仅从已核离线制品逐SHA读取，版权随制品保存，不改系统安装。Dateutil保留warnings-as-errors，通过实际pytest-cov登记no_cover；时区仅取冻结离线tzdata。业务与回归预算分别实测，Packaging的1024MiB／600秒回归不扩展其256MiB业务或账号容量；旧四十仓冻结私有runner不原地更新。

**第三阶段原生扩展与只读夹具**：Pyrsistent、Python-Constraint和Wrapt只在本次`/work`受控树从实际候选C／Python源码强制构建；setup、配置、测试和构建脚本从固定baseline恢复。`extra_implementation_files`仅允许原版已有的精确路径，拒绝缺失、链接、越界及pytest控制注入。`native_modules`逐个核当前解释器EXT_SUFFIX、实际路径和SHA，不能以同名Python模块冒充扩展；另核Pyrsistent／Wrapt默认对象确实绑定C实现。Cython只读docstring与原文相同时不重复赋值，变化仍须恢复或拒绝。Pendulum的固定Rust原件明确`rebuilt_in_current_run=false`，本轮分别核Rust绑定与完整Python模式，不声称重建Rust或允许未重建的源码修改。

`_system_libraries`只接受固定清单SHA及`artifacts/tk-libs`、`artifacts/gettext-libs`、`artifacts/graphviz-libs`内同一目录的普通成员，逐成员SHA校验，拒绝跨目录混用和链接；LD_LIBRARY_PATH来自实际已核清单父目录。Graphviz工具、插件、对应版权及完整源码原件随环境封存。仅Pendulum的两条固定时区fixture启用`fixture_symlink_semantics`：核原Git目标文本、内部普通目标及SHA后，在独占私有测试树恢复相对链接；正式seed及只读baseline保持原link blob文本，其他别名仍复制普通文件。不得创建外部目标或链接父目录。

**dotenv CLI与第二批套件**：dotenv固定 `package=dotenv,implementation_dir=src/dotenv,import_root=src`；TOMLKit／sqlite-utils／Tenacity导入根为`.`。sqlite-utils显式启用已冻结Hypothesis分发的 `_hypothesis_pytestplugin`，不依赖关闭autoload后消失的隐式插件。Typer与dotenv的子进程绑定只写`/work`下本次独占venv的纯路径`.pth`，purelib须位于该venv，系统或外部共享解释器拒绝。dotenv额外以排他创建生成该venv `<venv>/bin/dotenv`，固定目标 `dotenv.__main__:cli`、0755；已有入口或链接拒绝覆盖。路径文件及新入口注册退出清理，直接CLI测试实际导入受控src；不能用安装发行包或仅`python -m`代替原生可执行入口。

**真实子测试合同**：仅显式`subtests=True`的套件冻结子项；pytest取真实`SubtestReport.context._to_json()`，unittest取原生addSubTest／addSkip回调。条目为`parent_nodeid,ordinal,when,context,outcome`，context恰为`msg`（null或字符串）及`kwargs`（字符串键／序列化字符串值）。同父节点按实际出现ordinal保留重复context，不折叠；仅允许已收集主节点的call阶段。schema1合同新增可选subtests，旧suite保持原行为；启用套件的候选合同缺少／为空须拒绝，候选完整子项与冻结集合逐项相等，失败／xpass不能被父项passed遮蔽。unittest子项跳过可能省略父项addSuccess，须保留父项已执行与各子项skip；子项失败仍使父项失败。主节点、子项、收集skip和JUnit元素分别对账，不能用suite汇总tests属性替代。Tenacity真实185主项／15子项、XML185元素及汇总200是独立口径，不重复计数。

**大集合子项表示**：`subtest_contract`未指定时继续冻结及输出原完整列表。显式`sha256-v1`保存完整有序记录的数量及SHA；仅SQLGlot使用`sqlglot-subtests-v1`，保留完整父项、阶段、上下文、结果和重复次数，只移除观察ordinal并排序多重集。唯一地址规范化限`tests.test_expressions.TestExprs.test_convert`中完整匹配的PointClass默认repr；SQL十六进制字面、其他msg及kwargs不得改写。摘要头为`format,count,sha256`，全部实际子项仍先经过既有校验及合法结果检查，再逐SHA匹配，不能采样、去重或忽略失败。

原始观察全部写入私有`subtests.json.gz`，元数据为`file,sha256,count,bytes,expanded_bytes,observed_order_sha256`；拒绝覆盖。校准时将完整原件及SHA封存进项目verification，运行结果只返回摘要头和原件元数据，保持4MiB合同及2MiB产品输出上限，不把完整大列表塞进stdout。独立审计须同时核冻结控制器、完整基线原件、数量、父项及全量摘要，旧列表比较不变；从已核源码字节加载控制器，避免冻结输入中的pyc读写。SQLGlot原生发现和loader不改，只将缺省或显式None的ProcessPoolExecutor默认并发设为2，显式非None参数保持并在finally恢复构造器；完整原测试仍全部执行。其业务512MiB／30秒、回归3072MiB／360秒是当前镜像实测值，不增加账号资源或平台上限。

**上游文件表示与运行取证**：来源清单同时记录Git blob及mode；内容快照禁止真实symlink时，上游文档link blob可按原目标文本字节存普通文件，明确表示差异并保留完整许可／文档原件，不能伪称原类型未变。普通上游执行位在源码Git／Docker交付保持；既有快照只按路径／字节／大小封存并统一物化0644，不承诺模式保真。TOMLKit固定测试子模块独立来源／许可、完整展开，不能用空目录或Python3.12 TOML1.0解析器否决TOML1.1语料。私有评审挂载检查先将runtime私有根按data相对路径映射到host_data，再与Docker Mounts.Source双向比较父子重叠，不能跨命名空间直接比路径。source.created_at／released_at包含启动配置及释放后取证收账，不能当精确holder占用区间；实际工作窗口、进程清理、holder采样和源码门禁分别报告，缺逐holder事件不得声称完整时序已重建。

**Git 字节保真**：正式 `resources/project-library/**` 使用 `-text eol=lf`，本任务冻结研究证据使用`-text`。嵌套上游`text=auto`继承LF导出规则，显式binary仍保留字节；不修改上游属性文件。Dateutil的NEWS／docs/make.bat另被上游显式指定CRLF，普通Git检出可能转换。官方CI使用manage.py build，该入口只在临时源码副本调用`restore_upstream_checkout_bytes`：仅这两个精确路径的已核原blob SHA或整份CRLF转换SHA可接受，全部预检后恢复原blob字节；未知修改、文件或父目录链接拒绝，执行位不变，缺少整个项目时不增文件。Git证据沿真实checkout-index后使用相同恢复函数，分别记录`raw_checkout_bytes_equal`与`production_source_restoration`，不得把恢复后相同说成原始检出相同；Docker COPY验证正式恢复后的完整树。

Dynaconf的76份和Flask的一份固定公开.env原件沿既有精确路径／SHA与Docker逐文件放行列表交付，不放开其它环境文件。python-frontmatter固定`seed/library/AGENTS.md`按来源清单精确保留，本地工具AGENTS.md仍忽略。提交前从索引导出内容，按上述生产恢复规则逐文件核清单／字节／执行位，并重新加载`ProjectLibrary`比较摘要；工作区校验不能替代Git导出校验。上游空白、原始帮助输出及补丁上下文原样保存，原创实现仍做空白检查。

