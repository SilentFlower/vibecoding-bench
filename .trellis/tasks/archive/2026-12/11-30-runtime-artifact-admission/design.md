# 四项局部校验清理设计

## 既有入口

- manage.preflight 仅删除数据目录名称条件，保留其它现有预检。
- native_sender.installed_versions 解释标签集合，仅返回当前已支持的 293；历史无标签保持默认。
- cluster_deployment.py 的 _prepare_control 沿原健康获取流程比较 protocol/node_key/deployment/release/state 所需字段。
- V2 保持已发布的 _program_install(version)、configured_cli_version 及原会话/进程合同。启动从现有 .v3-cli-install.json 读取 program_sha256，缓存纳入该摘要。历史缺省按所选目录原有回退摘要兼容。

## 权限与恢复

安装回执由 root 拥有且禁止组/其他用户写入。安装入口公开只含安装身份的回执，旧私有回执在原准备入口迁移，同时处理程序目录可遍历性。原 293 准备分支和备份回执消费者同步这一权限事实。实际字节仍在原使用边界核对。

## 精确回退

回退前快照位于 /tmp/runtime-admission-shrink-ue_url0q。从本会话原始补丁逆向预演，逐段识别并复核上下文；原 dirty 文件和并行凭据/V2/AGY 改动保留。原规范新增段按更新前快照核对。

## 验证边界

覆盖四项正常兼容样本及其原错误边界。执行直接受影响的部署、标签、节点健康、V2、备份与账号准备测试。Rust/TS/Python 回退按引用、构建和现有有效证据复核，复用无变化的原全量记录。

## 发行候选来源

隔离检出基线 b96e9cc35fa6b815b0ea7df47ff205a5b26937c1，对应已验签 v1.50.6。原发行已有 293 与直发 2.1.321 选择，本次仅在选择后读取对应目录回执并迁移两条既有准备入口的权限。
