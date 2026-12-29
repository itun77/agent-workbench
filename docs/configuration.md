# 项目、模型与执行器配置

## 目录布局

引擎源码目录、用户数据目录与各目标 Git 仓库须分开放置，不得相互嵌套：

- **源码目录（运行期只读）**：存放引擎代码、[`config.toml`](../config.toml)、`prompts/`、`schema/`、`examples/`、[`projects/demo.example.toml`](../projects/demo.example.toml) 及测试。
- **用户数据目录（固定为 `~/.agent-workbench/`）**：存放本机覆盖配置 `config.local.toml`、项目注册文件 `projects/<name>.toml`、请求去重索引 `requests/`、运行记录与草稿 `runs/`、以及长期历史台账 `data/history.jsonl`。只读查询命令不会自动创建该目录，首次写入时按需创建。

## 注册目标项目

参照源码目录中的 [`projects/demo.example.toml`](../projects/demo.example.toml) 创建 `~/.agent-workbench/projects/<name>.toml`：

- 配置 `name`、`workspace`（绝对路径）、`test_suites`、`default_suite`、`final_suites`、`generated_files`，以及可选限制项（`max_revisions`、`test_timeout_sec`、`untracked_max_mb`、`diff_max_bytes`）。
- 任务单中的 `project` 字段必须与文件名 `<name>` 和配置中的 `name` 完全一致。
- 首次接入建议先用临时仓库演练，核实账号身份、权限、费用及允许外发的数据范围。

## 内置执行器（Runners）对比

| Runner | 协议 / 模式 | 审查只读保障 | 说明 |
| --- | --- | --- | --- |
| `gui_manual` | 人工交接包（默认） | 依赖人工操作 + 事后树校验 | 默认绑定到实施与审查，可在任意 GUI 客户端选用任意模型 |
| `codex_cli` | `codex exec`（stdin 输入，`-o` 独立落盘最终消息） | **OS 级沙箱**（`--sandbox read-only`，实施用 `workspace-write`） | 显式 `--ignore-user-config` 与 `approval_policy=never`，Windows 默认带 `windows.sandbox=mxc` |
| `agy_cli` | `agy` `stream-json` | **应用层隔离**（临时导出副本 + 会话级 `--settings` deny + 工具审计 + 副本与主工作区双校验） | 不提供 OS 级只读/防读保证，全局 hooks/插件/MCP 与仓库内 `AGENTS.md` / `.agents/` 仍可能加载，**仅限可信仓库**，不可替代 `codex_cli` 的 OS 级沙箱 |
| `claude_cli` | 预留模板（默认未启用） | 取决于自定义配置 | 需自行补全 `cmd` 与权限参数并验证后再启用 |

## 角色组合（Profiles）与切换

- **首次启动绑定组合**：例如 `wb run <编号> --profile neon`（默认由 `agy_cli` 的 `gemini-4-neon-medium` 实施、`codex_cli` 的 `gpt-6.3-astra` 独立只读审查），或 `wb run <编号> --profile codex`（两个独立 Codex 进程分工）。组合在 `config.toml` 的 `[profiles]` 下定义，只绑定本次运行，续跑无需再传。
- **单次切换**：确认允许外发该项目数据后，可在等待审查时执行 `wb run <编号> --runner codex_cli`（可附 `--model <名>`）。模型为空时不传模型参数（采用客户端默认）；切换 Runner 且未指定模型时，使用新 Runner 的 `default_model`。
- **模型记录与约束**：工作台不会自动降级或切换供应商，也不控制客户端计费方式。记录中的 `requested_model` 来自配置，`actual_model` 来自客户端启动头，无法证实底层模型快照；无法核实时统计标为未知。换机前请核对执行器路径、模型可用性与订阅额度。
- **提示词字节上限**：Runner 支持 `prompt_max_bytes`（`agy_cli` 默认 `180000`，避免 `stream-json` 单消息过长被静默截断）。超限时实施阶段自动降级为 `diff --stat`；审查阶段超 `diff_max_bytes` 或 `prompt_max_bytes` 时，会对单文件差异 ≥ 32 KiB 的普通结构化数据文件（`.json`/`.jsonl`/`.ndjson`/`.csv`/`.tsv`，仅非重命名的新增与修改）自动按体积从大到小折叠为统计与 Git blob SHA-256 摘要（不放宽 `allowed_files`），折叠后仍超限且非生成、非结构化普通文本差异合计 ≥ 32 KiB 时改为按需审查。全量按任务起点计算，增量只算本轮且沿用不折叠本轮数据的规则。清单列出必审文件、状态与补丁行段（改名拆为删除和新增）。Codex 和人工按清单用只读 Git 逐文件读取，agy 在隔离副本同一资料目录读取累计 `cumulative_diff.patch` 或增量 `round_diff.patch`。完整必审补丁留在运行目录。必须逐段核实并在 `PASS` 回执中声明 `"coverage":"FULL"`，资料不可用或版本不符须 `BLOCKED`。历史和摘要记录审查范围、交付方式、按执行器协议编码的提示词字节和实际交付差异字节（按需时含清单、统计与折叠摘要），均非 token 数。不满足阈值或清单仍超任一预算时触发 `DIFF_LARGE` 暂停。

## 本机覆盖（`config.local.toml`）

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

## `codex_cli` 沙箱验证与自定义 Runner

- **Windows MXC 沙箱验证**：`codex_cli` 默认启用 `approval_policy=never` 与 `windows.sandbox=mxc`，不读取个人配置。该用例默认在日常离线单测中跳过，安装或升级后，在工作台根目录设 `WB_RUN_SLOW=1` 运行（Windows 无 `python` 命令时可用 `py -3`；PowerShell 可先执行 `$env:WB_RUN_SLOW="1"`）：
  ```bash
  WB_RUN_SLOW=1 python -m unittest discover -s tests -p test_runners.py -k codex_exec_sandbox -v
  ```
  该用例通过本机回环服务模拟模型，让真实 Codex CLI 验证读文件、查 Git、拒绝审查写入及允许实施写入；**跳过不代表通过**。若遇到权限或执行故障，先查看运行目录下的 `*.stderr.log`，核对 `approval: never` 与对应的 `sandbox`。写权限不足或策略不允许 MXC 时，保持隔离并改用已验证入口或人工交接。
- **接入其他 CLI**：在 `runners.<name>` 下配置 `cmd`、`model_args`、`step_args` 和 `output_mode`（参考 `codex_cli` 的 `{model_args}`、`{step_args}`、`{final_file}`、`{model}` 占位符与分步权限）。先验证 stdin、最终消息提取、退出码、超时杀进程树和实际权限，再绑定到角色。

## 从旧版单目录布局离线迁移

若此前将私有运行数据保存在引擎源码目录中，切换版本前请按以下顺序离线迁移：

1. **先收尾暂停中的运行**：完成或中止所有未终态运行，确认 `wb status` 无输出、无运行中的工作台进程，且各目标仓库无遗留 `wb.lock`；在切换代码前留存 `wb stats` 输出作为对照基线。
2. **复制旧数据到 `~/.agent-workbench/`**：将源码目录中实际存在的 `projects/<私有>.toml`、`runs/`、`data/` 与 `config.local.toml` 复制到 `~/.agent-workbench/` 对应路径（保留源码目录的 `projects/demo.example.toml`；目标已存在时先人工核对，避免覆盖）。
3. **核验后再清理旧副本**：核对文件清单与内容，确认 `wb status <历史编号>`、`wb stats`（与迁移前一致）及 `wb status` 正常后，再删除源码目录中的旧私有数据。
