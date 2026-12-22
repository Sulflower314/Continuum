# Continuum 架构基线

本文将方案 B 收敛为 Issue #1、Issue #2、Issue #3、Issue #6 和 Issue #7 的工程边界。当前交付包含命令行骨架、原始证据导入、Codex/Claude Code 本地会话解析、客户端覆盖报告、可审核语义记忆和合成夹具约定。真实会话和个人数据仍位于源码仓库之外。

## 目标

Continuum 连接两类连续性。第一类是跨 AI Agent 之间的工作连续性，第二类是个人经历、项目变化和任务证据组成的时间线连续性。源码仓库保存工程、文档、配置模板和人工合成夹具。真实档案、数据库、凭据、日志和 Obsidian Vault 位于仓库之外。

## 组件职责

| 组件 | 职责 | 数据方向 |
| --- | --- | --- |
| CASS | 发现和搜索本地 Agent 会话 | 只提供发现线索 |
| 原始证据层 | 保存来源消息、时间信息、导入运行和证据索引 | 形成可复核事实 |
| 任务层 | 保存任务快照、状态转换和事件日志 | 形成当前工作状态 |
| Hindsight | 由原始证据派生可审核语义记忆 | 可重建的下游数据 |
| MCP 或本地 HTTP 网关 | 提供任务和受限检索接口 | 通过受控接口访问 |
| Obsidian | 展示任务首页、快照和报告 | 生成视图与审核入口 |
| AgentCast | 调度参与工作的 Agent | 执行层，不是事实源 |

语义记忆库独立于任务库和证据库。候选、审核和撤回状态以本地 `memory.db` 为权威，Hindsight 只保存审核后的索引副本。

## 共享契约

Issue #2 原始证据与 Issue #4 任务事件库保持物理和职责分离。任务事件只保存轻量的 `evidence_ref`，不复制原始消息正文，不建立跨库外键。证据先完成落盘校验并取得引用，再写入任务事件。

Issue #4 使用独立 SQLite 文件保存 `tasks` 和 `task_events`。每次任务变更在一个事务内更新当前快照并追加事件，任务从 `revision = 1` 开始，所有后续写操作必须提交调用方读取的 `expected_revision`。版本不一致时返回冲突，事务不会留下部分更新。任务状态包括 `todo`、`in_progress`、`blocked`、`needs_user`、`completed` 和 `cancelled`。终态只能通过带理由的显式 `reopen` 回到 `todo`。

创建重试以第一条 `created` 事件的快照、actor 和证据引用为准。原请求重试会返回最新任务快照，不会追加事件或覆盖后续修改。同一 ID 的创建参数冲突会被拒绝。

任务事件保存变更前后快照、actor、记录时间、理由、完成验证和 `evidence_refs`。事件不会读取证据库，也不会保存对话正文。任务可以只追加一条决策或完成事项记录，`get_handoff()` 会同时返回任务快照、限定数量的最近事件和历史决策记录，供下一个 Agent 使用。

进入 `completed` 必须提供验证结果或显式用户确认。任务库和交接格式 v2 将 `user_confirmed` 独立于 `reason` 和 `verification` 保存。新事件使用布尔值。首次打开 v1 库时自动升级，旧事件的确认状态为 `null`（未知）。

跨模块时间使用带时区的 ISO 8601，内部统一按 UTC 处理。文件路径在进入索引前规范化，证据文件名使用稳定 ID 或固定长度哈希，避免把会话标题直接拼进深层路径。两个存储位置通过配置分别指定，默认不落入源码仓库。

后续 CLI 命令应保留稳定的退出码，并为自动化调用预留 `--json` 输出信封。Issue #2 和 Issue #4 的代码目录、测试目录及数据库职责分别维护，集成编排放在两者合流后完成。

## 数据流

```text
CASS 或正式导出
        │
        ▼
原始证据档案与索引 ── evidence_ref ──▶ 任务事件与快照
        │                                  │
        ├──────────────▶ Hindsight         └──────────────▶ Obsidian 生成视图
        │
        └──────────────▶ 原文检索
```

Issue #7 的审核、撤回和受限召回流程见 [`memory.md`](memory.md)。

## Issue #3 本地会话接入

`ctm sessions import` 只读取用户明确配置或默认约定目录中的 JSONL 文件。Codex 读取 `sessions` 与 `archived_sessions`，Claude Code 读取 `projects`。适配器只将用户与助手的可见文本规范化为证据层消息，系统记录、工具调用、工具结果和内部推理不会进入消息正文。

每条规范化消息保留来源、账号别名、工作区、会话 ID、消息 ID、角色、原始时间、原始会话文件路径和源文件行号。检查点按来源、账号和文件保存，追加导入从上次完成的位置继续，文件前缀变化时回退到全量重扫。覆盖报告按来源记录解析失败、不可读、未授权和缺少消息时间，`--dry-run` 只解析并返回统计，不创建数据库和档案。

## Issue #6 客户端覆盖

`ctm sessions coverage --json` 输出统一的 `covered`、`partial` 和 `unavailable` 状态。覆盖矩阵记录账号类型、客户端版本、获取方式、时间粒度、角色与分支、增量或导出周期和证据链接。外部网页导出只根据官方资料登记获取边界，未取得脱敏结构化样本时不写入适配器。

Codex CLI 和 Claude Code 的规范化记录保留 `parent_message_id` 和可选的 `branch_id`。证据库的当前消息、消息版本和检索结果都保留这些字段，原始来源记录继续进入按来源隔离的归档文件。

Hindsight 和 Obsidian 都是下游派生层，不能成为原始事实或任务状态的唯一来源。生成视图可以重建，用户审核结果通过受控接口写回相应数据层。

## 版本与许可记录

| 组件 | 目标版本 | 许可记录 | 状态 |
| --- | --- | --- | --- |
| CASS | `v0.11.0` | GitHub API 返回 `NOASSERTION / Other`，源码许可条款待人工复核 | 仅记录目标版本，未接入 |
| Hindsight | `v1.3.3` | 仓库提供 MIT LICENSE | 仅记录目标版本，未接入 |
| Python | `>=3.11` | Python 运行时许可由发行版提供 | Issue #1 已用于 CLI 骨架 |
| SQLite | Python 标准库支持 | SQLite 公共领域声明以官方项目为准 | Issue #1 仅作为后续设计依赖 |

官方参考链接如下。

- [CASS v0.11.0](https://github.com/Dicklesworthstone/coding_agent_session_search/releases/tag/v0.11.0)
- [Hindsight v1.3.3](https://github.com/hindsightai/hindsight/releases/tag/v1.3.3)
- [Hindsight 安装文档](https://hindsight.ai/oss/developer/installation)
- [SQLite FTS5](https://www.sqlite.org/fts5.html)
- [Model Context Protocol](https://modelcontextprotocol.io/)

## Issue #1 验收门槛

- 全新克隆可以安装并运行 `ctm --help` 和 `ctm --version`。
- `python -m unittest discover -s tests -v` 在不连接外部服务的情况下通过。
- `.gitignore` 忽略真实配置、个人数据、数据库、日志、凭据和 JSONL，只放行人工合成夹具目录。
- 合成测试使用临时目录，不读取真实会话、CASS、Obsidian 或用户档案。
- 不在本阶段写入业务数据库表，不接入真实 CASS、Hindsight 或 Obsidian 路径。

## 风险记录

- Windows 下 SQLite 连接必须显式关闭，后续任务要覆盖数据库锁和临时文件删除。
- 原始证据库和任务库分离后无法依靠单库事务，需要明确写入顺序和缺失证据的降级行为。
- 导入器必须限制文件名长度并统一 UTF-8，避免 Windows 深层路径和编码问题。
- 平台历史导出和本地会话格式仍需用合成样本和明确授权的数据逐项核验。
