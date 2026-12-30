# CLI 与自动化接口

## 快速开始

- **通过 Skill 规划交接**：在目标项目会话中调用 `plan-orchestrator`（如 Codex 中的 `$plan-orchestrator`），指定设计方案与项目名。Skill 会检查仓库现状、生成草稿、校验并展示范围与风险；经你明确确认后执行初始化并打印启动命令。
- **在终端启动与续跑**：`wb run` 始终由用户在终端执行。原始方案仅供背景参考，实际执行以初始化时固化保存的任务单为准。

[`examples/demo.json`](../examples/demo.json) 演示了任务单格式（Schema 定义见 [`schema/tasks.v1.schema.json`](../schema/tasks.v1.schema.json)）。以下命令中的草稿路径、项目名和运行编号需替换为实际值（若 Skill 已完成初始化，直接从 `wb run` 开始）：

```bash
# 校验并初始化任务单
wb validate ~/.agent-workbench/runs/_drafts/demo.json
wb init --tasks ~/.agent-workbench/runs/_drafts/demo.json

# 启动或续跑（交互终端自动展示彩色进度与 Spinner，设置 NO_COLOR=1 可禁用）
wb run "<编号>"

# 查看运行状态与下一步可用命令
wb status "<编号>"
wb status

# 查看长期统计
wb stats --project demo
wb stats
```

> 默认拒绝脏工作区；仅在了解已有未提交改动并明确批准后使用 `wb init --tasks <草稿> --allow-dirty`。不同终端可用同一编号续跑，同一 Git 仓库的关联 worktree 共享占用锁。

## 任务单独立预审（可选）

```bash
wb preflight tasks.json
wb preflight tasks.json --requirements requirements.md --profile codex
```

命令先执行任务单校验，再由独立审查会话只读核对业务规则、任务划分、验收方法及返工风险。默认使用当前 `review` 角色，若为 GUI 人工模式，请用 `--profile` 选择可用的自动审查组合。预审只使用组合中的审查角色，不改变后续运行配置。

预审只从本机用户数据目录的 `~/.agent-workbench/config.local.toml` 读取 `[preflight.privacy]`。用字符串数组 `exact_names`、`prefixes`、`suffixes`、`contains` 分别设置完整名称、前缀、后缀和包含片段，至少配置一项有效拦截条件。可选的 `allow_names` 只豁免完全匹配的单个路径段。逐段匹配忽略大小写，不扫描文件正文。规则缺失、为空或格式不合法时，预审在调用审查者前停止。规则不写入提示词和凭证，不用于正式审查或回归对照。

任务单、项目规则、引用的设计文档和可选的原始需求均须为 UTF-8 普通文件，单份上限 1 MiB，路径不得经过链接或联接点。原始需求和设计文档不能空白，也不能与任务单或彼此内容重复。没有独立需求或设计依据时，需求覆盖标为未核实。材料超出执行器预算时直接报错，不截断。

审查者在临时副本中查看工作区快照（包括未提交且未被忽略的改动），同时收到上述材料及测试命令。预审使用临时 Git 索引和对象目录，结束后清理。凭证中的 `tree` 用于比对快照标识，不保证可以从原仓库恢复未提交内容。预审不执行项目测试、不改写任务单、不占用运行锁，也不限制 `wb init`。

报告保存到 `~/.agent-workbench/preflights/<记录目录>/report.md`。`PASS` 和完整覆盖（`"coverage":"FULL"`）的 `REJECT` 另存 `receipt.json`，记录材料摘要、快照、模型及结论，供核对本次审查依据。凭证不代表人工批准。`BLOCKED` 或未完整覆盖的 `REJECT` 只保存报告；执行失败或回执无效时不签发凭证，已产出的原始输出或诊断日志保留到 `failed-*` 目录供排查。

## 常用子命令

| 命令 | 说明 |
| --- | --- |
| `wb skill [--json]` | 输出内置规划规程、当前合并生效的默认角色与可用 profiles 及最小示例任务单 |
| `wb schema` | 输出任务单 JSON Schema |
| `wb validate <file> [--json]` | 结合项目配置校验任务单草稿 |
| `wb preflight <file> [--requirements <file>] [--profile <名>]` | 独立预审任务单，输出结论和报告路径 |
| `wb init --tasks <file> [--allow-dirty] [--request-id <id>] [--json]` | 固化任务单、建立起点快照并分配运行编号（支持按项目请求号幂等去重） |
| `wb run <编号> [--profile <名>] [--json]` | 启动或续跑；`--profile` 仅在首次启动时绑定角色组合 |
| `wb run <编号> --from <implement\|test\|review>` | 暂停后从指定阶段重新执行 |
| `wb run <编号> --runner <名> [--model <名>]` | 在允许切换的状态下临时切换当前阶段执行器或模型 |
| `wb run <编号> --allow-scope-override --reason "<理由>"` | 越界暂停后，单次放行当前越界文件清单 |
| `wb run <编号> --from implement --reason "<人工决定>"` | 仅在 need_decision 暂停后，按原任务继续实施。可加 `--runner gui_manual` 人工接管 |
| `wb run <编号> --reason "<理由>"` | 外部进程中断暂停后，确认原进程已停止并继续 |
| `wb approve <编号> --reason "<理由>"` | 人工放行当前任务（不可绕过失败测试） |
| `wb rollback <编号> [--to-start]` | 显式回滚到当前任务起点（FINAL 回滚到最后完成快照）；加 `--to-start` 回到运行起点 |
| `wb abort <编号> --reason "<原因>" [--rollback]` | 终止运行并释放锁；记录中止原因，默认保留现场，加 `--rollback` 同时回滚到运行起点 |
| `wb status [编号] [--json]` | 查看指定或所有未终结运行的状态、锁信息与下一步可用命令（`--json` 须指定单个编号） |
| `wb result <编号> [--json]` | 读取已完成运行的冻结 JSON 交付结果（默认输出 JSON） |
| `wb stats [--project <名>]` | 读取 `~/.agent-workbench/data/history.jsonl` 输出通过率、驳回率等统计 |

## 退出码

| 退出码 | 含义 |
| --- | --- |
| `0` | 命令执行成功（或运行到达终态） |
| `1` | 参数、配置、校验或运行时错误 |
| `2` | 预审结论为 `REJECT` 或 `BLOCKED`，或正式运行已暂停（`PAUSED`） |
| `3` | 等待人工交接（`WAITING_MANUAL`） |

所有恢复动作均以 `wb status <编号>` 打印的可用命令为准。

## 结构化 JSON 接口、幂等初始化与结果交付

外部程序可直接通过本地命令行调用工作台，无须额外部署后台服务：

- **支持命令与信封格式**：`wb skill --json`、`wb validate <file> --json`、`wb init --tasks <file> [--request-id <id>] [--allow-dirty] --json`、`wb status <编号> --json`、`wb run <编号> [原参数] --json` 与 `wb result <编号> [--json]`（`result` 默认输出 JSON；`-h`/`--help` 仍输出常规帮助）。每次只输出单个 UTF-8 JSON 对象加换行，不混入 ANSI、进度条或日志：
  ```json
  {"version": 1, "ok": true, "command": "status", "data": {...}, "error": null}
  ```
  失败时 `ok=false`、`data=null`，`error` 的基本格式为 `{"code": "<错误码>", "message": "<脱敏说明>"}`。
- **初始化后的清理失败时**，`wb init --tasks <file> --json` 以 `1` 退出，返回 `error.code="operation_failed"`。只有当工作台核实本次运行已保存为 `READY` 且仍持有工作区锁时，才会额外返回 `error.run_id`。
  拿到编号后，先用 `wb status <编号> --json` 查询该运行，避免重复初始化。缺少 `error.run_id` 也不能断定运行未创建。
- **退出码与稳定错误码**：
  - 成功退出 `0`；`wb run --json` 返回 `PAUSED` 时退出 `2`、`WAITING_MANUAL` 时退出 `3`，两者均仍返回 `ok=true` 的有效运行快照；命令错误或 `result` 未就绪一律退出 `1`。
  - 常见错误码：`invalid_arguments`（含非法运行/请求编号、参数错误）、`not_found`、`invalid_tasks`、`busy`、`invalid_state`、`request_conflict`（同项目同请求号绑定了不同任务单字节、`allow_dirty` 或工作区）、`request_unavailable`（绑定记录或对应运行状态缺失/损坏，须人工核查）、`result_not_ready`（运行未到达 `DONE`，含 `ABORTED`）、`operation_failed`。
- **请求号去重（`--request-id`）**：
  - 请求号严格区分大小写，允许 `1..128` 个 ASCII 字母、数字、点、下划线和连字符（首字符须为字母或数字），按 `(project, request_id)` 与**任务单原始字节 SHA-256**、`allow_dirty` 及工作区路径去重；`init --json` 的 `data.reused` 标识本次是否复用既有运行。
  - 去重**只作用于初始化**：重复初始化返回已绑定运行的最新状态，**绝不会**自动启动、续跑、重跑、抢锁或修改锁。
  - 为保持幂等校验可验证，复用期间须保留对应的 `~/.agent-workbench/requests/` 绑定记录与 `~/.agent-workbench/runs/<编号>/` 运行目录。
- **长任务调用与只读轮询**：`wb run <编号> --json` 仍是同步命令；调用方可在后台拉起它，另起进程只读轮询 `wb status <编号> --json`（不创建目录或锁，仅返回最近保存的白名单进度快照，不暴露交付结果产物，也不推断外部进程是否存活）。
- **声明与读取冻结结果（`result_file` 与 `wb result`）**：
  - 任务单 v1 顶层可声明可选 `"result_file": "out/result.json"`：必须是规范 POSIX `.json` 相对路径，禁止通配符、上跳、绝对路径、`.git`、`.env*` 或凭据/敏感名称，且须**逐字列在至少一个任务的 `allowed_files` 中**。
  - 仅允许本轮新建结果：起始 Git 快照中已存在同路径时，`wb init` 会直接拒绝（不占用请求号与仓库锁）。
  - `FINAL` 全量回归通过且快照一致后，引擎直接从最终 Git tree 读取该普通文件 blob（拒绝符号链接、目录和子模块，大小上限 1 MiB），校验为 UTF-8 无 BOM 的严格 JSON 对象（拒绝重复键、`NaN`/`Infinity`、非法 Unicode 和过深嵌套），随原子状态冻结保存在运行目录（不写入 `history.jsonl`、常规 `status` 或日志）。缺失或校验失败走 `FINAL` 失败暂停，支持追加修复任务后重试。
  - 仅 `DONE` 状态可由 `wb result <编号>` 读取冻结结果（未声明 `result_file` 的新/旧运行返回 `"result": null`）；终态后修改或删除工作区原文件、Git 引用或日志不影响返回值。

最小调用示例（以 `demo` 项目为例）：

```bash
# 1. 校验任务单
wb validate ~/.agent-workbench/runs/_drafts/demo.json --json

# 2. 按外部请求号幂等初始化（重试返回同一 run_id 且 reused=true，不自动重跑）
wb init --tasks ~/.agent-workbench/runs/_drafts/demo.json --request-id demo-req-001 --json

# 3. 同步执行；另一个进程可随时只读查询进度
wb run "<编号>" --json
wb status "<编号>" --json

# 4. 仅在 status 到达 DONE 后读取冻结 JSON 结果
wb result "<编号>"
```
