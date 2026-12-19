# Vue 管理后台规范

## 适用范围

apps/web/；Vue 3、TypeScript 和 Vite。

## Guidelines Index

| 规范 | 说明 |
| --- | --- |
| [cc2api Frontend Guidelines](./frontend-guidelines.md) | 技术栈、API Client、鉴权、设置页与账号展示约定 |
| [控制台页面版本、导航与业务扩展契约](./console-pages-contract.md) | 品牌标志/版本导航、请求详情、AGY 卡片与节点 SSH 代理弹窗 |
| [控制台 UI 与复用控件（总览）](./ui-guidelines.md) | 视觉基准范围、组件接口签名、校验矩阵与 UI 子规范导航 |
| [视觉 Token 与基础控件](./ui-tokens-and-controls.md) | 第二版设计决定、视觉 Token、控件行为、日期筛选与宽屏指针 |
| [请求列表、封禁与系统设置表单](./ui-records-settings-and-blocks.md) | 请求诊断详情、会话封禁列表与系统设置草稿表单 |
| [外壳、系统更新弹窗与主题设置](./ui-shell-updates-and-theme.md) | 控制台侧栏外壳、登录页、系统更新步骤表与主题设置页 |
| [第二版原生页与预览状态](./ui-native-pages.md) | 任务/工程/运行环境原生页布局、预览状态与业务边界 |
| [正式控制台与账号首批迁移](./ui-console-accounts-migration.md) | 账号卡片契约、ProxyPicker 与请求/代理/令牌/封禁第二版页 |
| [组件细节、视口弹窗与公共分页](./ui-components-and-modals.md) | 一比一迁移取值、视口弹窗、Pagination 与原生工作区生命周期 |
| [共享操作反馈与工作区分区加载](./ui-workspace-and-feedback.md) | 共享反馈提示、任务选线与工作区分区加载阅读布局 |
| [控制台 UI 必需测试验收矩阵](./ui-tests-required.md) | 主题静态测试、浏览器验收与响应式回归矩阵 |
| [设置与数据库](../../gateway/backend/settings-database.md) | 后端字段及 API 合同 |

## Pre-Development Checklist

1. 阅读任务材料及本层相关规范，核对实际类型和调用入口。UI改动同时读取 [控制台 UI 与复用控件](./ui-guidelines.md)。
2. 搜索所有路径和合同消费者，读取跨模块权威规范。
3. 核对源码路径与容器、宿主固定包路径的归属。
4. 测试使用合成凭据和离线回环。

## Quality Check

在仓库根执行以下命令。模块内命令以 `cd` 为界：

```bash
npm --prefix apps/web ci
npm --prefix apps/web run build
```
