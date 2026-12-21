# 执行与回归

1. 在摘要子项完成后同步现场改动，核对依赖类型、既有测试与新版本差异。与前一子项修改同一函数时先回归前项用例。
2. 建立正常、异常和恢复路径的对照用例。按证据修复，记录剩余技术限制和需要线上取证的环节。
3. 在 services/orchestrator 执行 python3 -B -m unittest test_agy_environment，覆盖受管停机保留回执与派生副本清理。在 services/gateway 运行 cargo test --lib -- tui_hot_continuation_system_update_cutover tui_tool_history_conflicts。
4. 根据修改层执行完整检查，涉及网关时执行 cargo fmt --check 与 cargo test。核对与父任务集成结果。
