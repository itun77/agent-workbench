---
name: plan-orchestrator
description: 在已注册的本地项目中，把用户指定的设计方案拆成 Agent Workbench 任务单，校验并在明确确认后初始化。适用于计划交接与 wb init，不负责直接实施、审查或续跑。
---

# 将方案交给工作台

1. 规划会话第一步必须先运行 `wb skill` 与 `wb schema`。若 `wb` 不可执行、子命令不可用或返回配置错误，直接向用户报告错误并停止，不得自行猜测配置或绕过。
2. 严格以本次 `wb skill` 输出的权威规划规程、当前生效默认角色与可用 `profiles`、内置最小示例，以及 `wb schema` 输出的 JSON Schema 为准，完成方案核查、仓库现状检查、任务拆解、草稿保存、`wb validate`、人工确认与 `wb init` 交接。

不得替用户确认、执行 `wb run`、改业务代码、直接改运行状态或清理旧锁。初始化成功后结束本次交接。
