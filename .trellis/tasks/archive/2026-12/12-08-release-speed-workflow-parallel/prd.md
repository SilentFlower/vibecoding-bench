# 发行三期提速：工作流并行化与缓存拆分

## 目标

缩短 `flower2api 手动发布`（`.github/workflows/v3-release.yml`）从触发到系统版本可安装的总耗时。用户选择路线 1：只优化 GitHub Actions 工作流和构建脚本，不新增自有或大规格 Runner。

## 背景与实测

- 近 6 次发布总耗时 18m25s～22m09s。以 v1.57.0（Run `48008867218`，18m42s）为例：
  - 构建两个镜像 7m11s：`compiled-artifacts` 3m00s（含 Rust release 编译 2m17s）→ `control` 2m30s → `account` 1m06s，三段串行；`COPY --link project_library`（715 MB）从 GHA 缓存拉取约 55s；三次缓存导出共 62s，`control` 时间戳重写 27.5s。
  - 验收镜像内 AGY 能力 2m49s（`verify_agy_images.py`，两代 prepare 7.9s + 52.8s，shutdown 45.2s），排在构建之后串行。
  - 旧库升级与回退演练 2m44s（`verify_database_compatibility.py --workers 4`，8 个历史版本分两波 86s + 71s，CPU 满载）。
  - 共享构建缓存恢复 47s，job 结束时提取并保存 Cargo 缓存 57s；缓存键 `SOURCES` 同时哈希 `services/gateway/src/**` 与 `apps/web/**`。
  - 推镜像与打包 2m06s（`manage.py publish` 59s，上传 `v3-images.tar.gz` 67s）。
  - 合同单测与准备 1m52s（`verify_release_tests.py` 54s，检出 36s，工具准备 22s）。
- 现状：`release` 是单个 `ubuntu-24.04`（4 核）job，全部步骤串行。二期任务 `11-18-release-speed-runtime-version` 已完成运行时版本解耦和数据库演练四路并发，本任务不重复。

## 需求

- R1 关键路径并行：在不改变产物和验收内容的前提下，把互不依赖的步骤并行执行（合同单测与构建、`control` 与 `account` 封装、AGY 验收与旧库演练等），保留现有失败收口、签名门禁和 `concurrency` 互斥。
- R2 缓存拆分：Cargo 缓存键只随构建配方和依赖变化，源码改动（前端或网关）不再触发 job 结束时的缓存提取与重存。`project_library` 大层改用 GHCR registry 缓存一项待定：它要求把登录 GHCR 移到构建之前并新增一个缓存镜像包，而两种缓存都要下载同一 715 MB 层，收益不确定，未经决定不实施。
- R3 Rust 编译与链接提速：实测 `rust:1.96.0-slim-bookworm` 默认已经以 `-fuse-ld=lld` 使用自带 rust-lld 链接，无需改动。
- R4 计时可观测：每个阶段输出可比对的耗时事件，便于新旧发布逐段对照。
- R5 旧库演练分级（用户决定）：候选两库的数据合同与最新已签名发行一致时只演练最近 4 个历史发行；任一库合同变化或无法比对时演练全部 8 个。覆盖策略与来源数写入完成事件；证据文件字段由已部署实例严格校验，不能新增字段。代价：合同不变的发行不覆盖 5～8 个版本前且合同不同的实例直接升级，这类实例先升级到合同变化的那一版（必然演练 8 个）再继续。

## 验收

- 同一源码在新旧工作流产出等价的版本清单、镜像标签、AGY 验收结论，签名发布流程不变；任一并行步骤失败都在推送和签名之前终止发布。
- 数据合同不变时演练 4 个来源、变化时演练 8 个，完成事件写明 `source_policy` 与来源数，证据文件格式不变。
- 新工作流实测总耗时相对 v1.57.0 基线（18m42s）明显下降，逐段耗时可对照。
- 依赖未变的发布命中 Cargo 缓存且不重存；缓存不可用时仍沿普通构建路径成功。

## 范围外

- 自有或 Larger Runner（路线 2）。
- 发布后的节点换批、线上升级流程。
