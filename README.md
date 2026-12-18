# Agent Workbench

一台机器安装一份工作台。每个项目独立配置工作区、测试与范围，运行编号全局唯一。Gemini 等工具可在准备方案时调研。引擎按任务顺序执行实施、测试、独立审查，最后执行全量回归。回归修复也要经过测试和审查。

## 安装与接入

需要 Git 和 Python 3.11+，仅用标准库。引擎和各目标 Git 仓库分开放置，不要相互嵌套。

1. Windows 把工作台根目录加入用户 PATH，重启终端和客户端。`wb.cmd` 优先使用 py，随后尝试 uv 管理的本地解释器或 python。POSIX 给 `wb` 加执行权限并将所在目录加入 PATH。运行 `wb schema` 检查入口。
2. 将 `skill/plan-orchestrator/SKILL.md` 复制到支持该布局的客户端用户目录 `~/.agents/skills/plan-orchestrator/SKILL.md`，更新时同步同一源文件。确保客户端能读项目、运行 wb 和写入引擎的 `runs/_drafts/`。
3. 新项目参照 `projects/demo.example.toml` 创建 `projects/<name>.toml`（已被 `.gitignore` 忽略，不污染版本库），修改名称、工作区绝对路径、套件命令、回归套件和生成文件清单。任务单 project 要和文件名、name 完全一致。先用临时仓库演练，核实身份、权限、费用和允许发送的数据。
4. 在目标项目会话调用 `$plan-orchestrator`，指定方案和项目。Skill 检查现状，生成草稿，校验并展示范围和风险。用户明确确认后 Skill 初始化，并打印启动命令。启动和续跑由用户在终端执行。原始方案供参考，执行依据是初始化时保存的已确认任务单。

## 常用操作

`examples/demo.json` 只演示任务单格式。下列草稿路径、项目名和运行号需要换成实际值。若 Skill 已完成初始化，直接从 run 开始。

```bash
wb validate /path/to/agent-workbench/runs/_drafts/demo.json
wb init --tasks /path/to/agent-workbench/runs/_drafts/demo.json
wb run 20261216-001
wb status 20261216-001
wb status
wb stats --project demo
wb stats
```

默认拒绝脏工作区。仅在了解已有变更并明确批准后使用 `init --allow-dirty`。不同终端使用同一编号续跑，同一 Git 仓库的关联工作树共享占用锁。退出码 0 表示命令成功，1 为错误，2 为暂停，3 为等待人工。以 `wb status <编号>` 展示的可用命令为准。

- 人工模式下，在新会话中交付打印出的 `NN_manual_packet.md`。实施者在指定工作区修改文件。审查者只读，用户将回答按包中路径保存为 UTF-8。裁决最后两行分别为 `VERDICT: PASS`（也可 REJECT 或 BLOCKED）和 `SUMMARY: 一行说明`。确认工具已停，再执行相同的 run 命令。
- 暂停后按原因处理。`--from implement` 重新实施，`--from test` 重测，`--from review` 重审。FINAL 失败时可原样重跑，要求重新实施会追加修复任务。外部进程中断后先核实进程已停止。人工放行需 `approve <编号> --reason "理由"`，不能绕过失败测试。
- `abort <编号>` 保留现场并终止。仅显式 `rollback <编号>` 或 `abort <编号> --rollback` 才执行恢复，可能覆盖手工改动。默认回到当前任务起点，FINAL 回到最后完成快照。`rollback <编号> --to-start` 和终止时的回滚回到运行起点。遇到路径冲突先检查备份和现场。

## 切换模型与入口

首次启动用 `wb run <编号> --profile neon`，由 Gemini 4 Neon Medium 实施，GPT-6.3 Astra 独立只读审查。`--profile codex` 让两个独立的 Codex 进程分工。组合在 `config.toml` 的 `profiles` 下定义，只绑定本次运行，续跑无需再传。本机定制（如调整模型名、CLI 路径、自定义组合或默认角色）可写入工作台根目录的 `config.local.toml`（已被 `.gitignore` 忽略），引擎会按表递归合并覆盖 `config.toml` 并执行完整校验。切换机器时先核对执行器安装路径、模型可用性和订阅额度。不会自动降级或切换供应商。记录中的 requested_model 来自选定配置，actual_model 来自客户端启动信息，无法确认底层模型快照。

`config.toml` 的 `roles.implement` 和 `roles.review` 分别指定 runner、model、prompt 和超时。默认都使用 `gui_manual`，可在 GUI 中选择 Opus 或其他模型。模型为空时不拼接模型参数，使用客户端默认。切换 Runner 时如未指定模型则使用新 Runner 的 default_model。实际版本无法核实时统计标为未知。

确认允许发送该项目数据后，可在等待审查时执行 `wb run 20261216-001 --runner codex_cli`，或在初始化前于 `config.local.toml` 中将 `roles.review.runner` 设为 `"codex_cli"`。CLI 从 stdin 读取提示，审查使用 read-only，实施使用 workspace-write，禁用交互审批，最终消息单独落盘。写权限不足时检查工作区和客户端策略，或改用人工交接。工作台不控制客户端的计费方式。

`config.toml` 中 `codex_cli` 默认带 Windows MXC 沙箱参数，在 Windows 上要求系统和 Codex CLI 支持 MXC。工作台在 `exec` 子命令中显式指定 `approval_policy=never` 和 `windows.sandbox=mxc`，不读取个人配置。前者关闭交互审批，沙箱继续限制读写。在 macOS 或 Linux 上启用 `codex_cli` 时，请在 `config.local.toml` 中覆盖 `runners.codex_cli.cmd` 并移除 `"-c", "windows.sandbox=mxc"`。角色默认值全局生效。需要单次自动执行时优先使用已授权的组合。

安装或升级后，在工作台根目录运行 `python -m unittest discover -s tests -p test_runners.py -k codex_exec_sandbox -v`。该用例在 Windows 上通过回环服务模拟模型，让真实 CLI 验证读取文件、查询 Git、拒绝审查写入和允许实施写入。跳过不代表验证通过。遇到故障先查运行目录下的 `*.stderr.log`，确认 `approval: never` 和对应的 `sandbox`。策略不允许 MXC 时保留隔离，改用已验证的入口或人工交接。

Claude CLI 模板默认未启用。接入其他已核验的客户端时，在 runners 下配置参数数组 cmd、model_args、step_args 和 output_mode。参考 codex_cli 的占位符和分步权限。先验证标准输入、最终消息、退出码、超时和实际权限，再绑定角色。

`agy_cli` 审查时采用“临时导出副本 + 会话级 `--settings` deny 规则 + `stream-json` 工具审计 + 副本与主工作区双重校验”，不提供 OS 级只读或防读保证：全局 hooks、插件、MCP 外部配置和仓库内的 `AGENTS.md` / `.agents/` 仍可能被加载，仅适用于可信仓库，不可替代 `codex_cli` 的操作系统级只读沙箱。

## 证据与复盘

修复任务在任务项中填写 `"regression_tests": ["tests/test_example.py"]`，列出范围内本次新增或修改的具体测试路径。工作台在模块测试通过后，把相同测试文件叠加到任务起点的临时副本，使用相同命令复跑。旧代码须出现断言失败，审查者核对失败是否对应目标问题。临时副本只含 Git 快照，需要让测试命令在副本之外也能找到已安装的依赖。该记录证明新旧行为差异，无法证明开发过程中的实际先后顺序。

命令行审查只缺这项证据时，在 BLOCKED 裁决前紧邻一行输出 `EVIDENCE: REGRESSION`。引擎使用声明的路径或本次变化的 `tests/test_*.py` 自动补测并重新审查一次。再次阻塞、其他类型的阻塞和无法获得有效对照都会暂停。

在引擎根运行 `python -m unittest discover -s tests -v` 进行离线验证。运行资料位于 `runs/<编号>/`，包括 state.json、交接包、差异、测试日志与 summary.md。终态写入 `data/history.jsonl`。核对终态和历史后才可归档运行目录。统计只读长期历史，按项目、角色、入口、模型和模板哈希区分，结合样本量看通过率、驳回与人工放行。

同类问题至少出现两次再提炼通用规则，标注来源运行号和日期。优先落到测试、lint 或程序检查，再考虑项目 AGENTS.md、引擎 examples 和角色模板。自然语言约束不能替代程序检查。每份规则建议不超过 20 条，根据后续出现频率定期合并或清理。小样本只提供线索，不自动修改角色和模型。

## 边界

- 快照和回滚只保证 Git tree 语义。忽略文件、换行、时间戳、逐字节恢复和两次快照之间的短暂修改没有保证。
- 工作台不提供沙箱。Runner、测试、过滤器和外部工具可使用用户权限。只读提示和事后检查无法保证敏感文件不可读。遵守项目规则，禁止发送账户数据、凭据、密钥或未筛选日志。妥善保护运行目录。
- 占用锁只协调遵守协议的工作台进程，编辑器和外部工具仍可写入。进程状态不明时需人工核实。
- 不支持子模块、嵌套仓库或并行 Worker。GUI 需人工传递，模型别名、实际版本和 GUI 选择可能无法核实。
- 测试和跨模型审查提供证据，项目自身的审批、变更登记、复跑及人工决策仍须执行。
