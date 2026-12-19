# 工程静态界面规范

## 适用范围

apps/legacy-web/；原生 JS 页面及独立环境视图。

## Guidelines Index

| 规范 | 说明 |
| --- | --- |
| [Component Guidelines](./component-guidelines.md) | 视图/弹窗结构、第二版 `--ui-*` token 样式与 Vue 宿主复用 |
| [原生环境页与内核弹窗契约](./environment-view.md) | 独立环境页视觉一致性、内核准备/激活/回滚与 CRIU 弹窗 |
| [v3 登录终端与草稿契约](./login-terminal.md) | 终端重连、授权链接提取、独立授权码投递与未提交草稿 |
| [Quality Guidelines](./quality-guidelines.md) | 当前合同与验证要求 |
| [State Management](./state-management.md) | 当前合同与验证要求 |
| [账号环境共同合同](../../orchestrator/backend/account-runtime-v3.md) | 数据身份与生命周期的权威位置 |

## Pre-Development Checklist

1. 阅读任务材料及本层相关规范，核对实际类型和调用入口。
2. 搜索所有路径和合同消费者，读取跨模块权威规范。
3. 核对源码路径与容器、宿主固定包路径的归属。
4. 测试使用合成凭据和离线回环。

## Quality Check

在仓库根执行以下命令。模块内命令以 `cd` 为界：

```bash
node --check apps/legacy-web/app.js
node --check apps/legacy-web/projects.js
node --check apps/legacy-web/environments.js
```
