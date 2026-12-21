# 执行与回归

1. 在摘要子项完成后同步现场改动，核对依赖类型、既有测试与新版本差异。与前一子项修改同一函数时先回归前项用例。
2. 建立正常、异常和恢复路径的对照用例。按证据修复，记录剩余技术限制和需要线上取证的环节。
3. 在 deploy/flower2api 执行 python3 -B -m unittest test_agy_artifact.AgyRegistrationTests.test_tui_hot_wait_auto_parks_before_mcp_timeout_and_preserves_short_ttl。在 services/gateway 运行 cargo test --lib -- tui_drive_supervisor_auto_park tui_finish_claim_race tui_finish_parks。
4. 根据修改层执行完整检查，涉及网关时执行 cargo fmt --check 与 cargo test。核对与父任务集成结果。
