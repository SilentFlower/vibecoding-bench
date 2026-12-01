# 实现验证证据

## 检出和范围

- 源码：`/tmp/flower2api-simplify-build-image-422`，基线 `b85d882d2ef8213f031310f07395a2e47bb09c1d`。
- 产品代码集中于两工作流、候选专属链、宿主离线包空间检查、`tui_cold_history.py` 两处图片消费者及 `tui_session.py` 新问题准入和回执定位。
- 真实客户正文继续留在私有证据目录。入库图片夹具为合成PNG。

## 已执行

以下命令的工作目录为上述实现检出。

| 命令 | 结果 |
| --- | --- |
| `python3 deploy/flower2api/verify_database_definitions.py` | bench 6、gateway 20 定义通过 |
| `PYTHONPATH=services/orchestrator:deploy/flower2api:images/account /root/project/vibecoding-bench/.venv/bin/python -m unittest test_system_workflow test_system_host test_database_compatibility test_system_release_speed test_tui_cold_history test_tui_cache_policy` | 共126项，125项通过，1项既有可选Docker跳过 |
| `PYTHONPATH=services/orchestrator:deploy/flower2api:images/account /root/project/vibecoding-bench/.venv/bin/python -m unittest test_tui_session test_tui_cold_history test_tui_cache_policy` | 130项通过 |
| `PYTHONPATH=services/orchestrator:deploy/flower2api /root/project/vibecoding-bench/.venv/bin/python deploy/flower2api/verify_release_tests.py --python /root/project/vibecoding-bench/.venv/bin/python` | host 187、tui-kernel 9、orchestrator 39、publication 134，共369项，368项通过，1项既有可选Docker跳过 |
| `go run github.com/rhysd/actionlint/cmd/actionlint@v1.7.7 -shellcheck= .github/workflows/v3-build.yml .github/workflows/v3-release.yml` | 退出0；工作流测试同时逐run执行bash语法检查 |
| `git diff --check` | 退出0 |

发行日志：`/tmp/flower2api-simplify-build-image-422-release-tests.log`。

## 首阶段图片回环

- 入口：`verify_tui_cold_history.py --image-cache-contract`。
- 结果：`/tmp/flower2api-simplify-build-image-422-loopback-result.json`；日志：`/tmp/flower2api-simplify-build-image-422-loopback.log`。
- 真实网关与sender从本次检出的Rust源码编译，启用现有 `v3-verification,tui-v2-candidate`。Rust未作为产品改动。RustEmbed仅复用既有前端编译目录作为本地回环依赖；本测试覆盖HTTP模型链路。
- 一次性账号镜像：`ghcr.io/silentflower/flower2api-account:v3-ci-46372469571-1`，镜像ID `sha256:7678819f019b9fb8d13109932f97aa8e515a380ba11010f46e63ea5920794371`。容器网络为none。两个正式CLI字节分别与源码登记的2.1.293和2.1.321 SHA256一致。
- 宿主编译器使用较新glibc。验证容器通过私有 `/tmp/flower2api-simplify-verifier-runtime` 中的对应loader和运行库运行精确二进制，避免重用旧版Rust程序。此目录仅为本地验证设施。
- 首阶段合成输入含普通Messages和CC身份形状。其CC夹具当时只有官方system身份行；本轮补齐billing marker后的完整CC入口由下述56场景覆盖。首阶段24笔合法请求HTTP200、各一次尝试和模型投递，8笔错误工具ID请求HTTP400、零尝试和投递。
- 普通Messages工具续轮附加用户图片的既有纯结果边界仍为422。本轮修复沿既有入口处理合法图片缓存字段。
- 线上4份私有捕获各重放4个标记形状，16/16输入计划通过；无真实模型请求。摘要：`/tmp/flower2api-simplify-build-image-422-private-replay.json`。

## 本轮新问题与旧回执分离

- 账号回归命令：`PYTHONPATH=services/orchestrator:deploy/flower2api:images/account /root/project/vibecoding-bench/.venv/bin/python -m unittest discover -s images/account -p 'test_tui_*.py'`。
- 结果：207/207通过，5.574秒；日志 `/tmp/flower2api-simplify-new-question-account-tests.log`。新增 `test_tui_independent_history.py` 六个方法，分别覆盖两种入口的新send/新工具保留旧修订、进程退出与事件源重启、连续12次完成/取消/发送失败、满额等待与依赖位保护、同聊天两个waiter及取消、原活跃认领与lookup保护。
- 主窗口独立复验：普通Messages和完整CC各12个检查点通过；证据分别为 `/tmp/flower2api-1114-latency/recheck-supervision-ordinary.json` 和 `recheck-supervision.json`。重启后先发送新问题再交旧回执，仍各归原执行身份。
- 主窗口同key排队补核 `/tmp/flower2api-1114-latency/queue-key-current.json`：真实满额时两问题排队，释放一位放行第一条，释放第二位放行第二条；取消首条后余下问题正常获位。两场景结束均归还全部名额与waiter。
- 主窗口执行共享准入 `PYTHONPATH=images/account:services/orchestrator:deploy/flower2api /root/project/vibecoding-bench/.venv/bin/python -m unittest test_tui_kernel_admission`，4/4通过，0.598秒。
- 独立监督汇总 `/tmp/flower2api-1114-latency/supervision.json`，绑定 `tui_session.py` SHA256 `40e029d78d13ec65012935116ef4b2720ec18394cc208cf3621634ccb412dc13`。

## 本轮真实CLI完整回环

- 仍使用上述正式CLI、网关、sender及隔离模型收件。夹具为合成图片，容器网络为none。完整CC夹具具有官方system身份、billing marker、CLI headers与metadata。
- 日志 `/tmp/flower2api-simplify-build-image-422-new-question-loopback.log`，退出0；最终结果 `/tmp/flower2api-simplify-new-question-loopback-result.json`。主窗口独立派生核对 `/tmp/flower2api-1114-latency/cli-loopback-verification.json`。
- 普通Messages与完整CC分别覆盖无标记、缺省TTL、5m、1h；每组七阶段：当前图、错误工具ID、工具期间追加问题/图文、完整历史新问题再发工具、晚到原工具结果、同形重交原结果、新问题工具结果。
- 56场景全部通过，共40次本地模型投递，真实模型请求0。8次错误工具ID为HTTP400、零attempt与投递；8次重复旧结果为HTTP200、零attempt与投递，并逐字比较已交付响应。其余40次均HTTP200、各一次attempt与投递。每次实际模型收件核对图片内容、缓存标记及所属用户/工具消息；追加用户文本只出现一次。
- 普通入口沿既有“结果加末尾新指令”分支，图片放在工具结果中；完整CC另保留结果旁独立用户图。新问题已发送并发出新工具后，晚到旧结果仍按旧组恢复。
- 诊断准备时差使用首个 `attempt.started_at - request.started_at`，请求总时差使用 `request.finished_at - request.started_at`。下表仅取 `history_new_tool` 阶段；客户端总时长另以monotonic计时。内存准入约0.3毫秒属于独立低层验证。

| 入口 | 诊断准备时差 | 诊断请求总时差 | 客户端总时长 |
| --- | --- | --- | --- |
| 普通Messages | 0.605–1.036秒 | 2.253–2.768秒 | 2.670–2.770秒 |
| 完整CC | 1.021–1.063秒 | 2.630–2.978秒 | 2.633–2.981秒 |

- 这是本地CLI与隔离模型回环的实测数据。生产请求耗时由实际运行另行记录。
- 增量完成时的修改后检查暂停已由用户“下一步”解除。主窗口整体Check-All通过，复用当前有效证据并补跑内核交付9项（1.162秒）；CHK/FBK均为0。最终规范明确已消费回执拒绝及响应缓存幂等复用边界，差异检查通过。旧27文件Git计划作废。

复跑当前56场景完整链路：

```bash
docker run --rm --network none --user 0 --cap-add SYS_ADMIN --security-opt seccomp=unconfined --security-opt apparmor=unconfined \
  -v /tmp/flower2api-simplify-build-image-422:/work:ro \
  -v /tmp/flower2api-v2-v1-cargo/debug:/compiled:ro \
  -v /tmp/flower2api-simplify-verifier-runtime:/verifier-runtime:ro \
  -v /tmp/flower2api-simplify-verifier-cli:/cli:ro -w /work --entrypoint python3 \
  ghcr.io/silentflower/flower2api-account:v3-ci-46372469571-1 \
  deploy/flower2api/verify_tui_cold_history.py --gateway /verifier-runtime/claude-code-gateway \
  --sender /verifier-runtime/account-sender --image-cache-contract
```

## 交付后的验证

- 工作流推送到目标分支后，由正式GitHub运行核对push/PR只执行代码检查；后续授权发版记录完整构建、镜像验收、八来源演练与签名结果及实际耗时。
- 已安装宿主须依现有SOP刷新固定源码后核对准备与空间行为。正式发行和生产安装分别由对应流程承接。
