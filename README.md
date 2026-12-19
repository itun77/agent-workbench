# Agent Workbench

本地多项目 AI 编码工作台。单机安装一份引擎，为每个目标 Git 仓库独立配置工作区、测试套件与文件范围，分配全局唯一的运行编号，将一次改动拆成可审计、可回滚的流水线执行：

```text
方案拆分与校验 (plan-orchestrator / wb init)
  └─▶ 逐任务循环：[实施 IMPLEMENT] ─▶ [测试 TEST (+ 回归对照)] ─▶ [独立审查 REVIEW]
        └─▶ 全量回归 [FINAL]（失败可追加修复任务，同样经测试与审查）─▶ 终态入库 (history.jsonl)
```

## 安装与快速开始

需要 **Git** 和 **Python 3.11+**（仅依赖标准库）。引擎源码目录、用户数据目录与各目标 Git 仓库须分开放置，不得相互嵌套。

引擎与用户数据分目录存放：

- **源码目录（运行期只读）**：存放引擎代码、`config.toml`、`prompts/`、`schema/`、`examples/`、`projects/demo.example.toml` 及测试。
- **用户数据目录（固定为 `~/.agent-workbench/`）**：存放本机覆盖配置 `config.local.toml`、项目注册文件 `projects/<name>.toml`、运行记录与草稿 `runs/`、以及长期历史台账 `data/history.jsonl`。查询命令不会自动创建该目录，首次写入时按需创建。

### 1. 配置命令行入口

- **Windows**：将工作台根目录加入用户 `PATH`，重启终端与客户端。`wb.cmd` 依次尝试 `py`、`uv` 管理的本地 Python 解释器或 `python`。
- **macOS / Linux**：为 `wb` 添加执行权限（`chmod +x wb`），并将工作台根目录加入 `PATH`。

运行以下命令确认入口可用：

```bash
wb schema
```

### 2. 安装规划 Skill（可选，推荐）

将 `skill/plan-orchestrator/SKILL.md` 复制到支持该布局的客户端用户目录 `~/.agents/skills/plan-orchestrator/SKILL.md`（升级时同步同一源文件）。确保客户端有权读取目标项目、执行 `wb`、读取 `~/.agent-workbench/projects/` 并写入 `~/.agent-workbench/runs/_drafts/`。

### 3. 注册目标项目

参照源码目录中的 `projects/demo.example.toml` 创建 `~/.agent-workbench/projects/<name>.toml`：

- 修改 `name`、`workspace`（绝对路径）、`test_suites`、`default_suite`、`final_suites` 和 `generated_files`。
- 任务单中的 `project` 字段必须与文件名 `<name>` 和配置中的 `name` 完全一致。
- 首次接入建议先用临时仓库演练，核实账号身份、权限、费用及允许外发的数据范围。

### 4. 规划、初始化与执行

- **通过 Skill 规划交接**：在目标项目会话中调用 `plan-orchestrator`（如 Codex 中的 `$plan-orchestrator`），指定设计方案与项目名。Skill 会检查仓库现状、生成草稿、校验并展示范围与风险；经你明确确认后执行初始化并打印启动命令。
- **在终端启动与续跑**：`wb run` 始终由用户在终端执行。原始方案仅供背景参考，实际执行以初始化时固化保存的任务单为准。

`examples/demo.json` 演示了任务单格式。以下命令中的草稿路径、项目名和运行编号需替换为实际值（若 Skill 已完成初始化，直接从 `wb run` 开始）：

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

## CLI 速查与运行控制

### 常用子命令

| 命令 | 说明 |
| --- | --- |
| `wb schema` | 输出任务单 JSON Schema |
| `wb validate <file>` | 结合项目配置校验任务单草稿 |
| `wb init --tasks <file> [--allow-dirty]` | 固化任务单、建立起点快照并分配运行编号 |
| `wb run <编号> [--profile <名>]` | 启动或续跑；`--profile` 仅在首次启动时绑定角色组合 |
| `wb run <编号> --from <implement\|test\|review>` | 暂停后从指定阶段重新执行 |
| `wb run <编号> --runner <名> [--model <名>]` | 在允许切换的状态下临时切换当前阶段执行器或模型 |
| `wb run <编号> --allow-scope-override --reason "<理由>"` | 越界暂停后，单次放行当前越界文件清单 |
| `wb run <编号> --reason "<理由>"` | 外部进程中断暂停后，确认原进程已停止并继续 |
| `wb approve <编号> --reason "<理由>"` | 人工放行当前任务（不可绕过失败测试） |
| `wb rollback <编号> [--to-start]` | 显式回滚到当前任务起点（FINAL 回滚到最后完成快照）；加 `--to-start` 回到运行起点 |
| `wb abort <编号> [--rollback]` | 终止运行并释放锁；默认保留现场，加 `--rollback` 同时回滚到运行起点 |
| `wb status [编号]` | 查看指定或所有未终结运行的状态、锁信息与下一步可用命令 |
| `wb stats [--project <名>]` | 读取 `~/.agent-workbench/data/history.jsonl` 输出通过率、驳回率等统计 |

### 退出码

| 退出码 | 含义 |
| --- | --- |
| `0` | 命令执行成功（或运行到达终态） |
| `1` | 参数、配置、校验或运行时错误 |
| `2` | 运行已暂停（`PAUSED`），按 `wb status <编号>` 提示处理 |
| `3` | 等待人工交接（`WAITING_MANUAL`） |

所有恢复动作均以 `wb status <编号>` 打印的可用命令为准。

### 人工模式、暂停恢复与回滚

- **人工模式（`gui_manual`）**：将打印出的 `NN_manual_packet.md` 交给新会话处理。实施者在指定工作区修改代码；审查者须保持只读，并由用户将完整答复按包内指定路径保存为 UTF-8，末尾两行固定为：
  ```text
  VERDICT: PASS
  SUMMARY: 一行说明
  ```
  （裁决支持 `PASS`、`REJECT` 或 `BLOCKED`）。确认工具已停止操作后，再次执行 `wb run <编号>`。
- **暂停恢复**：
  - 按需使用 `wb run <编号> --from implement`（重做）、`--from test`（重测）或 `--from review`（重审）。
  - `FINAL` 全量回归失败时，可直接重跑 `wb run <编号>`，或使用 `--from implement` 追加修复任务（修复任务同样需通过测试与独立审查）。
  - 外部进程异常中断时，须先核实原进程已彻底停止，再执行 `wb run <编号> --reason "已确认原外部进程停止"`。
  - `wb approve <编号> --reason "理由"` 仅在当前版本具备有效测试凭证（或无改动跳过）时允许放行，不能绕过失败测试。
- **终止与回滚**：`wb abort <编号>` 默认保留工作区现场。只有显式执行 `wb rollback <编号>` 或 `wb abort <编号> --rollback` 才会恢复工作区，可能覆盖手工改动；遇到路径冲突时先检查备份引用与现场文件。

## 模型、执行器与本机配置

### 内置执行器（Runners）对比

| Runner | 协议 / 模式 | 审查只读保障 | 说明 |
| --- | --- | --- | --- |
| `gui_manual` | 人工交接包（默认） | 依赖人工操作 + 事后树校验 | 默认绑定到实施与审查，可在任意 GUI 客户端选用任意模型 |
| `codex_cli` | `codex exec`（stdin 输入，`-o` 独立落盘最终消息） | **OS 级沙箱**（`--sandbox read-only`，实施用 `workspace-write`） | 显式 `--ignore-user-config` 与 `approval_policy=never`，Windows 默认带 `windows.sandbox=mxc` |
| `agy_cli` | `agy` `stream-json` | **应用层隔离**（临时导出副本 + 会话级 `--settings` deny + 工具审计 + 副本与主工作区双校验） | 不提供 OS 级只读/防读保证，全局 hooks/插件/MCP 与仓库内 `AGENTS.md` / `.agents/` 仍可能加载，**仅限可信仓库**，不可替代 `codex_cli` 的 OS 级沙箱 |
| `claude_cli` | 预留模板（默认未启用） | 取决于自定义配置 | 需自行补全 `cmd` 与权限参数并验证后再启用 |

### 角色组合（Profiles）与切换

- **首次启动绑定组合**：例如 `wb run <编号> --profile neon`（默认由 `agy_cli` 的 `gemini-4-neon-medium` 实施、`codex_cli` 的 `gpt-6.3-astra` 独立只读审查），或 `wb run <编号> --profile codex`（两个独立 Codex 进程分工）。组合在 `config.toml` 的 `[profiles]` 下定义，只绑定本次运行，续跑无需再传。
- **单次切换**：确认允许外发该项目数据后，可在等待审查时执行 `wb run <编号> --runner codex_cli`（可附 `--model <名>`）。模型为空时不传模型参数（采用客户端默认）；切换 Runner 且未指定模型时，使用新 Runner 的 `default_model`。
- **模型记录与约束**：工作台不会自动降级或切换供应商，也不控制客户端计费方式。记录中的 `requested_model` 来自配置，`actual_model` 来自客户端启动头，无法证实底层模型快照；无法核实时统计标为未知。换机前请核对执行器路径、模型可用性与订阅额度。
- **提示词字节上限**：Runner 支持 `prompt_max_bytes`（`agy_cli` 默认 `180000`，避免 `stream-json` 单消息过长被静默截断）。超限时实施阶段自动降级为 `diff --stat`；审查阶段超 `diff_max_bytes` 或 `prompt_max_bytes` 时，会对单文件差异 ≥ 32 KiB 的普通结构化数据文件（`.json`/`.jsonl`/`.ndjson`/`.csv`/`.tsv`，仅非重命名的新增与修改）自动按体积从大到小折叠为统计与 Git blob SHA-256 摘要（不放宽 `allowed_files`），其余源码与文档仍保持全文审查，折叠后仍超限时触发 `DIFF_LARGE` 暂停。

### 本机覆盖（`config.local.toml`）

需要调整模型名、CLI 路径、默认角色或自定义 profile 时，在用户数据目录创建 `~/.agent-workbench/config.local.toml`。引擎会按表递归合并覆盖源码目录中的 `config.toml` 并执行完整校验。

示例：

```toml
# 1. 将默认审查改为 codex_cli（角色默认值全局生效；单次自动执行优先用 --profile）
[roles.review]
runner = "codex_cli"
model = "gpt-6.3-astra"

# 2. macOS / Linux 启用 codex_cli 时，覆盖 cmd 移除 Windows 专属的 windows.sandbox=mxc
[runners.codex_cli]
cmd = [
    "codex", "exec", "--ignore-user-config",
    "-c", "approval_policy=never",
    "{model_args}", "{step_args}", "-o", "{final_file}", "-"
]

# 3. 自定义角色组合
[profiles.my_pair]
implement = { runner = "agy_cli", model = "gemini-4-neon-medium" }
review = { runner = "codex_cli", model = "gpt-6.3-astra" }
```

### `codex_cli` 沙箱验证与自定义 Runner

- **Windows MXC 沙箱验证**：`codex_cli` 默认启用 `approval_policy=never` 与 `windows.sandbox=mxc`，不读取个人配置。安装或升级后，在工作台根目录运行（Windows 无 `python` 命令时可用 `py -3`）：
  ```bash
  python -m unittest discover -s tests -p test_runners.py -k codex_exec_sandbox -v
  ```
  该用例通过本机回环服务模拟模型，让真实 Codex CLI 验证读文件、查 Git、拒绝审查写入及允许实施写入；**跳过不代表通过**。若遇到权限或执行故障，先查看运行目录下的 `*.stderr.log`，核对 `approval: never` 与对应的 `sandbox`。写权限不足或策略不允许 MXC 时，保持隔离并改用已验证入口或人工交接。
- **接入其他 CLI**：在 `runners.<name>` 下配置 `cmd`、`model_args`、`step_args` 和 `output_mode`（参考 `codex_cli` 的 `{model_args}`、`{step_args}`、`{final_file}`、`{model}` 占位符与分步权限）。先验证 stdin、最终消息提取、退出码、超时杀进程树和实际权限，再绑定到角色。

## 回归对照证据、产物与自测

### 回归对照（`regression_tests`）

- 修复类任务可在任务项中填写 `"regression_tests": ["tests/test_example.py"]`（须位于 `allowed_files` 内且为本次新增或修改的测试文件）。
- 模块测试通过后，构建回归对照副本时，引擎以选定的旧实现快照为基准，叠加指定的回归测试文件，并同步候选版本整个 `tests/` 目录的差异（包括测试文件及夹具的新增、修改、删除、改名和恢复原状），再用与候选版本相同的测试命令复跑。旧代码必须出现明确的断言失败，供审查者核对失败是否对应目标问题。
- 临时副本只包含 Git 快照，需保证测试命令在副本之外也能找到已安装的依赖。对照结果用于证明新旧行为差异，不能证明开发过程中的实际操作顺序。
- **自动补证**：CLI 审查仅因缺少回归对照而阻塞时，在 `BLOCKED` 裁决前紧邻一行输出 `EVIDENCE: REGRESSION`，引擎会按声明路径或本次变更的 `tests/test_*.py` 自动补测并重审一次。显式声明 `regression_tests` 时固定使用任务起点。未声明时，修改已有实现优先使用任务起点；若起点对照退出码为 1 且结果为 `INCONCLUSIVE`，且上次驳回后有实现变更，则保留起点日志，改用上次驳回快照再对照一次。纯新增实现在首轮驳回后的后续修复中以上一轮驳回快照为基准。补测启动前若无可对照旧实现基准（首轮纯新增、仅改测试/生成文件）或旧驳回快照不可用，引擎会跳过自动补测、保留当前测试凭证并暂停；已进入补测（包括起点对照 `INCONCLUSIVE` 后回退或恢复补测）时，若对照未复现明确断言失败或旧驳回快照不可用，则按回归对照未通过暂停且不保留测试凭证；再次阻塞或其他类型阻塞均会暂停。

### 离线自测、运行产物与复盘

- **运行全部离线单测**（在引擎根目录执行，Windows 可将 `python` 替换为 `py -3`）：
  ```bash
  python -m unittest discover -s tests -v
  ```
- **运行资料与归档**：每次运行的 `state.json`、交接包、差异、测试日志与 `summary.md` 保存在 `~/.agent-workbench/runs/<编号>/`；终态摘要写入 `~/.agent-workbench/data/history.jsonl`。核对终态与历史记录后，方可归档或清理对应运行目录。
- **统计与复盘**时，`wb stats` 仅读取长期历史，按项目、角色、入口、模型和模板哈希维度汇总。评估通过率、驳回率和人工放行率时需考虑样本量。小样本仅供参考，工作台不会自动切换模型。将重复出现的问题提炼为通用测试时，使用最小合成数据。真实运行编号、日志和项目细节只保存在本机数据目录中。

### 从旧版单目录布局离线迁移

若此前将私有运行数据保存在引擎源码目录中，切换版本前请按以下顺序离线迁移：

1. **先收尾暂停中的运行**：完成或中止所有未终态运行，确认 `wb status` 无输出、无运行中的工作台进程，且各目标仓库无遗留 `wb.lock`；在切换代码前留存 `wb stats` 输出作为对照基线。
2. **复制旧数据到 `~/.agent-workbench/`**：将源码目录中实际存在的 `projects/<私有>.toml`、`runs/`、`data/` 与 `config.local.toml` 复制到 `~/.agent-workbench/` 对应路径（保留源码目录的 `projects/demo.example.toml`；目标已存在时先人工核对，避免覆盖）。
3. **核验后再清理旧副本**：核对文件清单与内容，确认 `wb status <历史编号>`、`wb stats`（与迁移前一致）及 `wb status` 正常后，再删除源码目录中的旧私有数据。

## 边界

- **Git tree 语义**：快照与回滚只保证 Git tree 语义；忽略文件、换行符、时间戳、逐字节还原及两次快照之间的短暂修改不作保证。
- **无内置沙箱**：工作台自身不提供 OS 级沙箱，Runner、测试命令、Git 过滤器及外部工具均以当前用户权限运行。只读提示与事后检查不能防止敏感文件被读取；严禁向外部模型发送账户数据、凭据、密钥或未脱敏日志，并妥善保管 `~/.agent-workbench/runs/` 目录。
- **协作式占用锁**：仓库锁仅协调遵守协议的工作台进程，编辑器或其他外部工具仍可直接修改工作区；进程状态不明时需人工核实。
- **仓库与并发限制**：不支持 Git 子模块、嵌套仓库或同一仓库下的并行 Worker；GUI 交接需人工传递，模型别名、实际版本和 GUI 选择可能无法核实。
- **人工责任不替代**：测试与跨模型审查仅提供决策证据，项目自身的审批、变更登记、复跑和最终人工拍板仍须执行。
