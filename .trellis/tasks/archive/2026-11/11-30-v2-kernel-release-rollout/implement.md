# 实施步骤

1. 从包含 `076addf65` 的 `flower2api` 发行线建立隔离实施目录。复核旧宿主的准备入口、SSH 实际账号批次、中央快切和后台阶段回执。共享工作区已有更新链改动，隔离实现并按实际差异验证集成。
2. 接入 V1 提醒选择的 SQLite 登记迁移、PostgreSQL 初始化及账号存储。贯通 `POST`、`PUT`、详情、分页和 `Accounts.vue`。跑旧账号默认、其它设置保存、凭据刷新与 V1/V2 往返的管理合同测试。
3. 在 V1 普通 Messages 组装时实现一次提醒投影。核对字符串、分块和空值，查看首条合适用户消息、同轮重试、工具续轮及带逐轮配置的消息级 `system`。回归完整原生和旧两种策略。
4. 在 `deploy/flower2api/manage.py`、`system_release.py`、`release_ci.py` 和账号镜像中接通配套制品摘要。检查完全构建、复用候选、正式签名及离线包的同源约束。冻结 v1.49.0 的真实清单作为兼容夹具。
5. 复用现有入库和活动选择操作，接入 `system_update_host.py`、`system_update_rollout.py` 和 `cluster_synchronization.py` 的适用入口。沿原操作记录持久化版本和恢复依据。覆盖早期旧宿主、来源错误、混合账号批次、旧 V2 在途、续接回退及并发切换。
6. 用同批签名候选、受控账号和本地模型验收中央更新和 SSH 节点同步。以活动旧热内核为起点，回读目标内核，保存 V2，再核对新会话模型实收和旧工具回执。用同批镜像从 V1 账号检查设置、模型实收的提醒与原生默认段及单次提交。把相同场景纳入发版验证。

## 验证入口

- 制品和签名使用 `deploy/flower2api/test_system_release.py`、`test_system_release_speed.py`、`test_system_platform_version.py` 及 `test_tui_kernel_delivery.py`。
- 切换、回退和恢复使用 `deploy/flower2api/test_system_host.py`、`test_cluster_system_update.py`、`services/orchestrator/test_cluster_synchronization.py` 和 `test_system_update_recovery.py`。
- 完整演练以 `deploy/flower2api/verify_system_update.py` 与 `verify_tui_account_switch.py` 的镜像、节点和公开 Messages 夹具为入口。验收分别记录摘要回读、账号生效、直发就绪和模型实收。
- V1 复用 `services/gateway/src/handler/router.rs` 的 `native293_saves_and_reports_client_system_prompt_policy`、`deploy/flower2api/verify_database_definitions.py`、`verify_accounts_design.py`、`verify_forwarding.py` 与 `services/runtime/tests/native/native.test.ts` 的原生响应对照。

## 本轮验收记录

- 实施工作区为 `/root/project/flower2api-v2-rollout-v1-reminder`，分支 `work/v2-rollout-v1-reminder`，基线为 `076addf65`。
- 隔离系统更新使用 v1.49.0 发布控制和账号程序、独立签名以及真实旧版数据合同。中央和回环 SSH 节点经原管理入口先准备候选，再激活 `1a39f703a7cd88447c18d6173c065185fd6655322034794e28eec4f1dbd485ec`。显式回退时两处读回原活动摘要。结果见 `/tmp/flower2api-v2-v1-signed-rollout-contract/results.json`。
- 发行校验四组通过。固定更新器最后一次有改动的单元回归为 29 项通过。覆盖坏包、原意图重试、同镜像控制换版、旧发送器退场及节点隔离。
- V1 通过浏览器保存和重新编辑，SQLite 第 19 步到第 20 步、使用 v1.49.0 网关回退再升级以及 PostgreSQL 实库刷新凭据。原生运行时的回环 TLS 模型端读到 V1 默认系统正文和一次用户提醒。Gateway 库测试 748 项通过，原生发布程序另完成真实回环测试。
- V2 缺省会话夹具经公开 Gateway 实测首轮和工具续轮均 HTTP 200，原进程接收工具回执一次，后台回切到 `native293`。官方 2.1.293 的满载、续用和退出夹具通过。镜像内置受管直发夹具使用已激活的同一 SHA256、原发送器和官方内外层 CLI，模型实收两次，首轮和原进程续轮各一次。验收见 `/tmp/flower2api-v2-v1-tui-installed-direct-verified.log`。
