---
name: ftl-mem
description: "通过纯 Node.js `ftl mem` 跨会话检索项目历史决策、任务文档、Spec、Git 历史与本地 Claude/Codex 会话记录（支持列出近期会话、清洗还原压缩前原话与追加决策笔记）。触发：查一下之前怎么定的、历史决策、搜记忆、查历史对话、记一下决策、session insight、ftl mem。"
---

# `ftl-mem` — 跨会话记忆检索与决策笔记

`ftl mem` 是**按需调用的能力工具而非强制流水线**——接手跨天任务、排查“当年为什么这么设计”或回顾历史对话决策时主动调用，零外部数据库依赖。

## 何时该查 / 何时别查

- **应该主动调用**：
  - 用户追问历史背景（“上次怎么解的”“之前讨论过吗”“为什么当时没用方案 B”）；
  - 启动新方案设计或重构前，发现可能与过往踩坑/历史决策重叠；
  - 排查似曾相识的 Bug、跨会话续接长任务或复盘已归档任务。
- **不必调用**：
  - 上下文就在当前对话窗口或可直接通过读源码/跑 `git blame` 唯一确定的事实；
  - 纯一次性小改动、拼写修正或明确全新的独立需求。

## 常用命令

```bash
# 1. 检索 workspace / tasks / spec 中的历史记录（支持 --since 日期过滤）
ftl mem search "<关键词>" --since 2026-11-01 --limit 15

# 2. 联动检索 Git 提交与本机同项目 Claude/Codex 会话记录（append-only 原文，已压缩会话同样可搜出压缩前原话）
ftl mem search "<关键词>" --include-git --include-sessions --json

# 3. 列出当前项目近期 Claude/Codex 会话，再用 show 清洗读取干净对话（自动滤掉工具输出与系统样板）
ftl mem sessions --limit 10
ftl mem show <会话引用> --around <命中行号> --context 4
ftl mem show <会话引用> --tail 20

# 4. 查看近期活跃文档与提交时间线
ftl mem recent --limit 10

# 5. 沉淀一条简短决策笔记至 .trellis/workspace/<developer>/notes.md
ftl mem note "选择乐观锁而非分布式锁，避免跨机时钟漂移" --title "扣款幂等选型"
```

## 查完如何处理与边界约定

- **先 `search`/`sessions` 再 `show`，禁止直接 `Read` 原始 JSONL**：原始会话文件常含数十 MB 工具输出与压缩重复摘要，用 `ftl mem show --around <line>` 可直接拿到干净的 `User` / `Assistant` 上下文与压缩边界（确需查看压缩摘要时再加 `--include-summaries`）；
- **扫描范围透明**：`search --include-sessions` 默认扫描各端最近 40 个本仓会话，若命中提示截断可配合 `--since` 或 `--max-sessions 0` 扩大范围；
- **不强制落盘**：拿到历史片段后按当下需要自主处置——直接内化指导当前编码、在对话中引用结论回答用户、仅在确实需要留痕时记一条 `ftl mem note` 或转交 `ftl-spec`；
- **短期决策/排障笔记**记入 `ftl mem note`（`.trellis/workspace/`，不进活规范）；
- **长期生效的跨模块不变量**用 `ftl-spec` 沉淀到 `.trellis/spec/`（优先下沉为项目单测/Linter）。
