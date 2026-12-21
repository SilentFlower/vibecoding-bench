# 执行顺序

- [ ] 先处理 shadow 子项，修复接手代码的构建问题并验证只读行为。各项动手前复读当前 Git 差异和关联定义。
- [ ] 依次推进 upgrade、parked、compaction、gemini。升级与停放修改同一组检查点时先重放前一项的测试。
- [ ] 汇总各项测试和日志证据。在 services/gateway 运行 cargo fmt --check 及 cargo test。在 deploy/flower2api 运行 python3 -B -m unittest test_agy_artifact。换代路径另运行编排器停机及更新测试。
- [ ] 回归主轮跨摘要、跨工具和跨版本的连续操作。只回退本轮增量，保留用户及其他会话内容。真实读取效果留待获准上线后的同口径复测。
