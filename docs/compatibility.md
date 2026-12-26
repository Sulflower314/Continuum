# 兼容性记录

本页记录来源的获取方式、字段范围和验证边界。`covered` 表示仓库已有适配器，并由合成数据验证角色、时间、去重、增量和分支字段。`partial` 表示仍有导出、版本或完整性待核验。`unavailable` 表示在当前用户授权范围和统一接口中没有可用的结构化来源。

## Issue #6 覆盖矩阵

资料和仓库记录核对日期为 2026-12-22。版本未锁定的客户端按核对日期记录，后续实测需要补充客户端版本、账号类型、脱敏样本编号和导出日期。

| 客户端或来源 | 账号类型 | 版本 | 获取方式 | 时间粒度 | 角色和分支 | 增量与导出周期 | 状态 | 官方资料或仓库证据 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Codex CLI | 本地 CLI，账号以别名记录 | Continuum 0.1.0，客户端版本待采样 | `CODEX_HOME/sessions` 和 `archived_sessions` 下的 JSONL | 消息或事件级，保留源时间原文 | 用户、助手可见文本，保留 `parent_message_id` 和 `branch_id` | 按来源、账号、文件保存检查点，追加续读，前缀变化时重扫 | `covered` | [解析器](../src/continuum/sessions/codex.py)、[合成测试](../tests/test_sessions.py) |
| Claude Code | 本地 CLI，账号以别名记录 | Continuum 0.1.0，客户端版本待采样 | `CLAUDE_CONFIG_DIR/projects` 下的 JSONL | 消息级，保留源时间原文 | 用户、助手可见文本，保留 `parentUuid` 映射的 `parent_message_id` 和 `branch_id` | 按来源、账号、文件保存检查点，追加续读，前缀变化时重扫 | `covered` | [解析器](../src/continuum/sessions/claude_code.py)、[合成测试](../tests/test_sessions.py) |
| Antigravity | 个人或组织 Google 账号 | 桌面端 2.42、CLI 1.6.2 本地核验 | 会话目录的 `transcript.jsonl` | 可见消息级 | 保留用户和模型文本及步骤编号 | 重新扫描并去重，云端覆盖待核验 | `partial` | [本地适配器](../src/continuum/sessions/local_history.py)、[官方会话搜索文档](https://antigravity.google/docs/search/) |
| WorkBuddy | 腾讯 WorkBuddy 桌面端和企业版账号 | 5.13.2 本地核验 | `.workbuddy/projects` 下的 JSONL | 消息级，零值记为未知 | 保留用户和助手可见文本及父消息 ID | 重新扫描并去重，其他账号覆盖待核验 | `partial` | [本地适配器](../src/continuum/sessions/local_history.py)、[腾讯技术对话文档](https://cloud.tencent.com/document/product/1831/134351) |
| Gemini CLI | 本地 CLI，按登录方式和项目采样 | 官方仓库版本待采样，资料核对于 2026-12-22 | 项目目录下的本地会话和 checkpoint JSON | 字段与精度待样本核验 | 提示、回复和工具记录可见，角色和分支映射待查 | 自动保存、追加和重写行为待查 | `partial` | [官方命令文档](https://github.com/google-gemini/gemini-cli/blob/main/docs/reference/commands.md)、[发布页](https://github.com/google-gemini/gemini-cli/releases) |
| ChatGPT 网页导出 | 个人账号 | ZIP 导入器已通过合成测试，真实导出待核验 | Data Controls 或 Privacy Portal 申请 ZIP | 读取消息生成时间 | 保留用户和助手可见文本及父节点关系 | 手动导出，重新导入可去重 | `partial` | [导入器](../src/continuum/sessions/chatgpt_export.py)、[OpenAI 导出说明](https://help.openai.com/en/articles/7260999-exporting-your-chatgpt-history-and-data) |
| ChatGPT 工作区导出 | Business、Enterprise、Healthcare 工作区成员 | 网页版本未锁定，资料核对于 2026-12-22 | 个人自助导出不适用，需工作区所有者或组织授权渠道 | 当前接口无法获取 | 当前接口无法获取 | 没有自助导出周期 | `unavailable` | [OpenAI 导出说明](https://help.openai.com/en/articles/7260999-exporting-your-chatgpt-history-and-data) |
| Claude 网页或 Desktop 导出 | 个人账号，Team 或 Enterprise 需管理员开启 | 资料核对于 2026-12-22 | Settings > Privacy > Export data，邮件下载导出包 | 导出字段与时间精度待样本核验 | 对话可导出，编辑和分支字段待查 | 按需申请，下载链接创建后 24 小时失效 | `partial` | [Claude 官方导出说明](https://support.claude.com/en/articles/9450526-export-your-claude-data) |
| Gemini 网页或 App | Google 个人账号，组织账号需管理员设置 | 网页和 App 版本待采样，资料核对于 2026-12-22 | Google Takeout 的 Gemini Apps 数据 | 活动记录到逐条消息的时间精度待查 | 提示和回复可导出范围待查，分支待查 | 单次或定期归档，重叠数据去重待查 | `partial` | [Google Gemini Apps 导出说明](https://support.google.com/gemini/answer/16920332) |
| DeepSeek 网页或 App | 登录账号，按地区和平台采样 | 资料核对于 2026-12-22 | 产品内数据管理导出历史对话 | 导出字段与时间精度待样本核验 | 历史对话可导出，分支和附件字段待查 | 手动导出，周期和增量键待查 | `partial` | [DeepSeek 官方隐私政策](https://cdn.deepseek.com/policies/zh-CN/deepseek-privacy-policy.html) |
| 豆包网页或 App | 消费端登录账号 | 资料核对于 2026-12-22 | 当前未确认官方结构化批量导出渠道 | 当前接口无法获取 | 当前接口无法获取 | 当前接口无法获取 | `unavailable` | [豆包隐私政策](https://www.doubao.com/legal/privacy) |

覆盖报告也可以通过稳定的命令入口查看。

```powershell
ctm sessions coverage --json
```

### 本地来源的验证内容

- Codex CLI 和 Claude Code 由合成 JSONL 验证用户与助手角色、消息时间、稳定消息 ID、重复导入、追加导入和文件重写后的重扫。
- Claude Code 的 `parentUuid` 和 Codex 常见的 `parent_id`、`parentId`、`parent_message_id` 会规范化为 `parent_message_id`，可选的来源分支标识规范化为 `branch_id`。原始来源记录仍按原文归档。
- 检查点按来源、账号和文件保存。重复运行不会重复导入，追加运行只读取新增部分，来源文件前缀变化时回退到全量重扫。
- 真实客户端版本和账号授权样本没有写入仓库，也没有用真实会话替代合成夹具。外部来源状态需要获得用户授权并取得脱敏样本后才能升级。

## 既有组件资料

| 组件 | 版本或环境 | 已核对内容 | 状态 |
| --- | --- | --- | --- |
| Windows | Windows 11 本地工作区 | Continuum 本地安装、`ctm --help`、`ctm --version` | 已验证 |
| Python | 3.13.5，项目要求 3.11 或更高版本 | 项目测试和合成会话测试 | 已验证 |
| CASS | `v0.11.0` | 上游 Windows x64 发布包和 PowerShell 安装入口 | 上游资料已核对，本地待接入验证 |
| Hindsight | `v1.4.1`（`hindsight-api-slim[local-onnx,embedded-db]`） | Windows 11 + Python 3.13.5 仓库外独立 venv、内置 `pg0`、`none` 无 LLM 模式 + `intfloat/multilingual-e5-small` ONNX + `rrf`，已实测 `retain` / `recall` / `delete` 与小样本对照评测 | 已联调验证 |
| Obsidian | 未锁定版本 | 只记录生成视图边界 | 待验证 |
| AgentCast（可选） | 外部 Agent 调度器 | 可选配合使用 | 不属于项目运行时依赖 |

## 来源与验证边界

- 上游资料包括版本发布页、安装文档、配置文档和官方隐私或导出说明。它们只说明组件自身的支持范围和获取方式，不替代本项目的脱敏样本验证。
- 本地测试只覆盖 Continuum 的 Python 工程、`ctm` CLI、合成会话记录和证据层导入，不代表外部客户端已经安装、启动或联调。
- CASS 尚未在本机安装、启动或接入；Hindsight 1.4.1 已在仓库外独立虚拟环境完成本地启动与合成小样本端到端联调（见 [`docs/memory-evaluation.md`](memory-evaluation.md)）。Obsidian 尚未作为事实来源接入。

Issue #7 的 Fake 后端与真实 Hindsight 1.4.1 HTTP 契约（`retain`、`recall`、`delete`）及合成小样本端到端召回质量已在本机验证通过。真实个人历史库回填仍按需人工审核推进。
