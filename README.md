# Agent Workbench

本地多项目 AI 编码工作台。单机安装一份引擎，为每个目标 Git 仓库独立配置工作区、测试套件与文件范围，将一次改动拆成可审计、可回滚的流水线执行：

```text
方案拆分与校验 (plan-orchestrator / wb init)
  └─▶ 逐任务循环：[实施 IMPLEMENT] ─▶ [测试 TEST (+ 回归对照)] ─▶ [独立审查 REVIEW]
        └─▶ 全量回归 [FINAL] ─▶ 终态入库 (history.jsonl)
```
初始化前可用 [`wb preflight`](docs/cli.md#任务单独立预审可选) 独立检查任务划分、设计依据和验收标准。预审不启动开发，也不改变初始化条件。


## 核心理念

Agent Workbench 旨在提高软件研发的质量和效率，减少重复劳动、无效返工和不必要的人工干预。我们认为，一个成熟的自动化开发系统应该具备四种核心能力。

- **设计能力**：理解需求和现有系统，提前明确关键业务规则、职责边界和设计约束。
- **规划能力**：将复杂工作拆分为规模合理、目标明确、可以独立验收的任务。
- **验收能力**：通过独立、可复核的证据，验证交付结果是否真正满足需求。
- **纠偏能力**：及时识别原有判断或计划中的问题，分析原因并提出调整建议，由人工决定是否调整设计、规划或实施方案。

这四项能力是工作台持续演进的方向，也是我们判断工作台是否有效的依据。

## 安装

需要 **Git** 和 **Python 3.11+**（仅依赖标准库）。引擎源码目录（运行期只读）、用户数据目录（固定为 `~/.agent-workbench/`，首次写入时按需创建）与目标 Git 仓库须分开放置，不得相互嵌套。

1. **配置命令行入口**
   - **Windows**：将工作台根目录加入用户 `PATH` 并重启终端（`wb.cmd` 依次尝试 `py`、`uv` 定位的本机解释器或 `python`）。
   - **macOS / Linux**：执行 `chmod +x wb`，并将工作台根目录加入 `PATH`。
   - 运行 `wb schema` 确认命令可用。
2. **安装规划 Skill（可选）**
   - 将 [`skill/plan-orchestrator/SKILL.md`](skill/plan-orchestrator/SKILL.md) 复制到 `~/.agents/skills/plan-orchestrator/SKILL.md`。
   - 该文件为稳定薄引导壳，规划会话中会自动运行 `wb skill` 与 `wb schema` 读取当前引擎规程与合并生效配置，首次复制后日常升级无需反复重拷。
3. **注册目标项目**
   - 参照 [`projects/demo.example.toml`](projects/demo.example.toml) 创建 `~/.agent-workbench/projects/<name>.toml`。
   - 如需调整默认执行器、模型或角色组合，可创建 `~/.agent-workbench/config.local.toml` 覆盖 [`config.toml`](config.toml)。

## 文档指引

- **CLI 与自动化接口**：[`docs/cli.md`](docs/cli.md) — 快速开始、子命令与退出码、结构化 JSON 接口、幂等初始化与冻结结果交付
- **项目、模型与执行器配置**：[`docs/configuration.md`](docs/configuration.md) — 目录布局、项目注册、Runner 对比、Profile 切换、`config.local.toml` 与沙箱验证
- **运行流转、回归对照与安全边界**：[`docs/workflow.md`](docs/workflow.md) — 人工交接、暂停恢复与回滚、`regression_tests` 对照证据、运行产物与系统边界
- **模板与规范参考**：
  - [`projects/demo.example.toml`](projects/demo.example.toml) / [`examples/demo.json`](examples/demo.json) / [`schema/tasks.v1.schema.json`](schema/tasks.v1.schema.json) — 项目配置模板、示例任务单与 JSON Schema
  - [`skill/plan-orchestrator/SKILL.md`](skill/plan-orchestrator/SKILL.md) — 方案拆分与交接 Skill
  - [`AGENTS.md`](AGENTS.md) — 本仓库开发与测试规范
