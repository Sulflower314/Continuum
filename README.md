# Continuum

Continuum（连续体）用于连接跨 AI 的工作连续性和个人时间线连续性。命令行简称为 `ctm`。

## 当前阶段

Issue #3 已加入 Codex CLI 和 Claude Code 的本地 JSONL 会话解析与证据层导入入口。真实会话、个人档案、数据库、日志和 Obsidian Vault 都不放入源码仓库。

Issue #4 已实现独立的任务状态库。`TaskStore` 通过 SQLite 保存任务快照和追加式事件，写操作使用 `expected_revision` 做乐观并发控制，`get_handoff()` 返回有限的任务接续上下文。任务库只保存不透明的 `evidence_ref`，不复制证据正文。

Issue #7 已加入独立的可审核语义记忆库。候选记忆经过单一提取队列、去重、冲突识别和人工审核后才进入 Hindsight。撤回会持久化 tombstone，阻止相同来源重新提取。详细流程见 [`docs/memory.md`](docs/memory.md)。

Issue #6 已建立更多客户端和网页导出的覆盖矩阵。覆盖报告使用 `covered`、`partial` 和 `unavailable` 三种状态，本地 Codex CLI 与 Claude Code 适配器保留父消息和可选分支字段，外部来源只在官方资料和脱敏样本足够时升级状态。

Issue #8 提供可重建的 Obsidian 任务首页、项目快照、任务详情页、来源覆盖报告、语义记忆卡片和记忆审核队列。任务证据只展示不透明的原始 ID，不读取或复制证据正文。语义记忆视图只读取已经存在的本地记忆库，记忆库尚未建立时跳过这些视图，不生成占位页面。

Issue #9 提供版本化的个人时间线报告。报告可以按事件时间或消息时间生成月度、年度或自定义范围，保留模糊精度和未知时间，列出任务事件、来源覆盖、数据缺口以及可回查的 evidence ID。重复生成同一范围会产生新版本，历史正文和摘要保存在 `timeline.db`，Obsidian 报告索引会同步更新。

Issue #10 提供数据维护流程。`ctm maintenance verify` 使用合成数据演练增量导入、损坏记录、失败重试、离线记忆后端、备份轮换、清理期限、恢复迁移、删除和重新导入。备份清单保存文件校验值，恢复后会重新打开各数据层执行兼容迁移。详细命令和测量口径见 [`docs/maintenance.md`](docs/maintenance.md)。

## Windows 开发

需要 Python 3.11 或更高版本。建议在 PowerShell 中创建仓库外的虚拟环境，安装本地项目后运行基础检查。

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python -m pip install --upgrade pip setuptools
.\.venv\Scripts\python -m pip install .
.\.venv\Scripts\ctm --help
.\.venv\Scripts\ctm --version
.\.venv\Scripts\python -m unittest discover -s tests -v
```

任务库可以直接通过 Python API 或 CLI 使用。CLI 会输出 JSON，任务数据库默认使用 `CONTINUUM_TASK_DB`，其次使用 `CONTINUUM_DATA_DIR/tasks.db`，最后使用用户目录下的 `.continuum/tasks.db`。

```powershell
ctm task --db .\tasks.db create task-1 --project-id demo --goal "完成任务状态库" --actor user
ctm task --db .\tasks.db get task-1
ctm task --db .\tasks.db handoff task-1
```

Obsidian 视图通过 `ctm obsidian task-home` 生成。请分别配置生成目录和手写目录；生成器只会写入 `--generated-dir`，不会创建或写入 `--handwritten-dir`，并拒绝把源码仓库（包括 `--repository-root`）配置成生成目录。导出范围必须显式指定 `--project-id` 或 `--scope all`，未授权项目不会进入首页、项目页或任务详情。

```powershell
ctm obsidian task-home --db .\tasks.db --generated-dir D:\Notes\ContinuumGenerated --handwritten-dir D:\Notes\ContinuumManual --project-id demo
ctm obsidian task-home --db .\tasks.db --generated-dir D:\Notes\ContinuumGenerated --project-id demo --dry-run --json
ctm obsidian task-home --db .\tasks.db --memory-db D:\ContinuumData\memory.db --generated-dir D:\Notes\ContinuumGenerated --scope all
```

首页列出各项目快照入口、阻塞信息、下一步行动、状态分组和来源覆盖报告。项目快照页展示任务统计、进行中任务、阻塞项、下一步及任务链接；任务详情页提供原样证据 ID 和证据引用区。记忆卡片显示审核状态、事实内容、scope、版本和证据 ID；审核队列给出当前 revision 和 `ctm memory review` 命令示例。生成器在覆盖或清理前复核文件的原始字节，检测到手写修改时保留文件。相同任务快照重复生成的字节保持一致，每个文件通过临时文件和原子替换更新，失败后可直接重试。

同一生成目录一次只允许一个同步。若同步锁已被占用，请等待当前同步结束后重试。生成器在 `.continuum-task-home.lock` 上持有系统文件锁，进程结束时自动释放。预览模式不会创建或获取此锁。

时间线报告通过 `ctm timeline report` 生成，`--timeline event` 使用事件时间，`--timeline message` 使用消息时间。`--project-id` 可以限制证据 workspace 和任务 project_id。报告版本可以通过 `ctm timeline list` 和 `ctm timeline compare` 查看。

维护操作可以通过 `ctm maintenance` 进入。

```powershell
ctm maintenance verify --json
ctm maintenance backup --data-dir D:\ContinuumData --backup-root D:\ContinuumBackups --generated-dir D:\Notes\ContinuumGenerated --retention-days 30 --json
ctm maintenance measure --data-dir D:\ContinuumData --generated-dir D:\Notes\ContinuumGenerated --json
```

```powershell
ctm timeline report --period monthly --year 2026 --month 1 --timeline event --json
ctm timeline report --period annual --year 2026 --timeline message --generated-dir D:\Notes\ContinuumGenerated
ctm timeline list --json
ctm timeline compare monthly-2026-01-event-v1 monthly-2026-01-event-v2 --json
```

如果环境不能联网，需要提前在虚拟环境中提供 `setuptools`，再使用 `--no-index --no-build-isolation --no-deps .` 安装本地项目。

真实数据目录通过环境变量 `CONTINUUM_DATA_DIR` 约定，并应位于仓库之外。`.env.example` 只提供示例，不包含密钥或个人路径。PowerShell 会话中可先执行 `$env:CONTINUUM_DATA_DIR = 'C:/Users/your-name/AppData/Local/Continuum/data'`。

## 本地会话接入

默认扫描以下目录中的 JSONL 文件。

- Codex：`CODEX_HOME/sessions` 和 `CODEX_HOME/archived_sessions`，未设置 `CODEX_HOME` 时使用用户目录下的 `.codex`
- Claude Code：`CLAUDE_CONFIG_DIR/projects`，未设置 `CLAUDE_CONFIG_DIR` 时使用用户目录下的 `.claude`

先执行 dry-run 查看统计，再执行实际导入。

```powershell
.\.venv\Scripts\ctm sessions import --dry-run --json
.\.venv\Scripts\ctm sessions import --source codex --dry-run --json
.\.venv\Scripts\ctm sessions import --source claude-code
.\.venv\Scripts\ctm sessions coverage --json
```

`--root` 可以重复指定会话文件或目录。数据库和原始证据档案默认写入 `CONTINUUM_DATA_DIR`，也可以用 `--database` 和 `--archive-dir` 分别覆盖。导入器按来源、账号和文件保存检查点，追加运行只处理新增部分。JSON 报告按来源列出解析失败、不可读、未授权和缺少消息时间的统计。`sessions coverage --json` 输出 Issue #6 的客户端覆盖矩阵。

还可以单独选用 `--source codebuddy`、`workbuddy`、`antigravity`、`antigravity-cli` 或 `deepseek-harness` 导入这些客户端的本地可见文本。反重力读取本地 transcript，DSH 的压缩会话需要带 Zstandard 支持的 Node.js。重新运行会按来源、账号和消息 ID 去重。默认的 `--source all` 仍扫描 Codex 和 Claude Code 的会话根。

ChatGPT 网页历史通过官方导出包接入。收到文件后，可先预览 ZIP 或已解压目录中的会话。导入器只读取 `conversations.json` 和带编号的会话 JSON。

```powershell
.\.venv\Scripts\ctm sessions import --source chatgpt --root 'D:\Exports\chatgpt-export.zip' --dry-run --json
```

## 设计边界

- 原始证据负责保存可复核来源，任务库负责保存当前状态和事件日志。
- 任务事件只引用不可变的 `evidence_ref`，不复制原始对话正文。
- CASS 负责发现会话，Hindsight 负责派生语义记忆，Obsidian 负责生成视图。
- AgentCast 负责执行调度，后续通过 `ctm` 或受控接口访问数据层。

详细架构见 [`docs/architecture.md`](docs/architecture.md)。

时间线报告的版本、时间筛选和回查规则见 [`docs/timeline.md`](docs/timeline.md)。

语义记忆的本地审核命令和网关权限见 [`docs/memory.md`](docs/memory.md)。真实 Hindsight 服务只在显式配置 `--hindsight-url` 后使用，离线验收结论见 [`docs/memory-evaluation.md`](docs/memory-evaluation.md)。

本地 MCP 和 HTTP 网关的安装、客户端配置与接续示例见[本地任务网关](docs/local-task-gateway.md)。

一键同步、每 15 分钟定时自动同步（含每日首次开机 AI 复盘）与 Obsidian 双向控制面板见[同步与控制面板](docs/sync.md)。
