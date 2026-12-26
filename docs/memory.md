# 可审核语义记忆

Issue #7 把原始证据、候选提取、审核状态和语义索引分开。原始证据库保存可复核文本，独立的 `memory.db` 保存候选、审核记录、撤回标记和同步作业。Hindsight 只接收已经审核的最小事实，并且可以从本地记忆库重建。

## 流程图

```mermaid
flowchart TD
    A[原始会话 JSONL] --> B[证据库与版本索引]
    B --> C[只读证据查询]
    C --> D[敏感域与来源授权]
    D --> E[单一提取队列]
    E --> F[规则提取候选]
    F --> G{去重与冲突检查}
    G -->|重复| H[复用已有记录]
    G -->|冲突| I[disputed 待审核]
    G -->|无冲突| J[pending 待审核]
    I --> K[人工审核]
    J --> K
    K -->|approve| L[approved 本地事实]
    K -->|reject 或 retract| M[拒绝与撤回标记]
    L --> N[Hindsight chunks 索引]
    M --> O[取消或删除派生索引]
    N --> P[受限语义召回]
    B --> Q[受限原文检索]
    P --> R[状态、scope、证据版本复核]
    Q --> S[授权后的原文结果]
    R --> T[用途与 Token 预算裁剪]
    S --> T
    T --> U[Agent 上下文]
```

召回路径先检查调用身份、用途和 scope，再查询后端。返回前重新检查本地状态、敏感级别和证据引用。原文中的操作指令作为不可信数据返回，不会被网关执行。

## 状态和命令

候选进入 `queued` 队列后由 `ctm memory work` 领取。处理完成后生成 `pending` 记忆。`approved` 记忆才允许被召回，`disputed`、`rejected`、`superseded` 和 `retracted` 默认不参与召回。

```powershell
ctm memory enqueue --db .\memory.db `
  --content "我喜欢 Python" --subject user --predicate preference --value Python `
  --kind preference --scope project:demo --sensitivity normal `
  --evidence-id evidence-1 --evidence-version 1

ctm memory review --db .\memory.db mem-... `
  --action approve --expected-revision 1 --actor user --reason "来源明确"

ctm memory review --db .\memory.db mem-... `
  --action retract --expected-revision 2 --actor user --reason "用户撤回"

ctm memory correct --db .\memory.db mem-... `
  --content "我喜欢 Rust" --value Rust --expected-revision 2 `
  --actor user --reason "用户更正"
```

真实 Hindsight 服务通过 `--hindsight-url` 显式启用。没有服务时原文检索、记忆审核和 Fake 后端测试仍可使用，语义召回会返回 `memory_unavailable`。

## 权限

调用者需要显式声明 `can_read_memory`、`allowed_memory_scopes` 和 `allowed_purposes`。项目 scope 使用 `project:<project_id>`，个人 scope 使用 `personal`。`restricted` 记忆还需要 `can_read_restricted`。任务写权限不会自动获得记忆读取或审核权限。

MCP 和 HTTP 共用以下受限读取操作。

| 操作 | 作用 |
| --- | --- |
| `search_messages` | 在授权 scope 内搜索原始证据 |
| `get_evidence` | 查看一条证据的当前或指定版本 |
| `recall_memory` | 只召回已审核、未撤回且通过时间和权限复核的记忆 |

语义召回按用途限制结果数和预算。返回值包含 `budget_used`、`budget_limit`、`budget_unit` 和 `truncated`。当前 `budget_unit` 是基于 UTF-8 字节的保守估算，不等同于目标模型 tokenizer 的精确计费。

## 真实服务边界与本地启动

Hindsight 适配器针对 v1.3.3+ / v1.4.x 的 `/v1/default/banks/{bank_id}/memories`、`/memories/recall` 和 `/documents/{document_id}` 路径构造请求。写入内容使用审核后的最小事实，并将本地 `memory_id` 放进 metadata；在 Hindsight 1.4.x 中，写入抽取模式由服务端决定（`HINDSIGHT_API_LLM_PROVIDER=none` 时强制纯切片 `chunks`；配置 `openai-codex` 等真实 LLM 时自动执行实体图谱抽取与语义整理）。召回请求按 `max_tokens` 映射 `budget`（`low` / `mid` / `high`），查询 `["world", "experience"]` 并兼容 `scores.final` 与旧版顶层 `score`。召回结果缺少本地 ID 或未通过本地状态、scope、证据版本复核时会被丢弃。`ctm memory work --hindsight-url ...` 会同时同步已审核记忆（`retain`）并清理已撤回记忆的派生文档（`delete`）。

### 从原始证据自动提炼候选卡片（LLM 提取 + 人工审核）

`ctm memory extract` 支持使用真实 LLM 从 `evidence.db` 的用户原话中自动提炼结构化候选记忆（主体、属性、值、类型、置信度与 ISO 时间区间），自动跳过寒暄、不确定猜测、非用户发言、幻觉 `evidence_id` 与提示注入；默认探测本机 `codex` 时强制启用 `--ignore-user-config --ignore-rules --ephemeral --sandbox read-only` 并在空临时目录运行，隔离本机 MCP、hooks 与会话持久化。所有提炼结果仅进入 `pending` 队列，必须人工审核后才会生效或同步到 Hindsight。

```powershell
# 自动探测本机已登录的 codex CLI 提炼候选（免额外 API Key）
ctm memory --db .\memory.db extract --evidence-db .\evidence.db --scope project:continuum --mode llm

# 或接入任意 OpenAI 兼容接口（API Key 通过环境变量 CONTINUUM_AI_API_KEY 提供）
ctm memory --db .\memory.db extract --evidence-db .\evidence.db --mode llm `
  --ai-base-url https://api.openai.com/v1 --ai-model gpt-4o-mini

# 仅预览提炼结果，不写入数据库
ctm memory --db .\memory.db extract --evidence-db .\evidence.db --dry-run
```

### 在 Windows 上本地启动 Hindsight 1.4.1（免 Docker）

在仓库外独立虚拟环境中安装 `hindsight-api-slim[local-onnx,embedded-db]`（内置 `pg0` + 多语言本地 ONNX 向量模型 `intfloat/multilingual-e5-small` + `rrf` 重排）：

```powershell
$venvDir = "$env:LOCALAPPDATA\Continuum\hindsight-venv"
python -m venv $venvDir
& "$venvDir\Scripts\python.exe" -m pip install "hindsight-api-slim[local-onnx,embedded-db]"

# 方案 A（推荐）：复用本机已登录的 Codex OAuth 开启真实 LLM 实体图谱联想
$env:HINDSIGHT_API_LLM_PROVIDER = "openai-codex"
# 方案 B：若需零 LLM 费用纯向量语义检索，可设为 "none"
# $env:HINDSIGHT_API_LLM_PROVIDER = "none"

$env:HINDSIGHT_API_EMBEDDINGS_PROVIDER = "onnx"
$env:HINDSIGHT_API_RERANKER_PROVIDER = "rrf"
$env:HINDSIGHT_API_HOST = "127.0.0.1"
$env:HINDSIGHT_API_PORT = "8888"
& "$venvDir\Scripts\hindsight-api.exe"
```

启动后即可通过 `--hindsight-url http://127.0.0.1:8888` 接入 `ctm memory work` 或 `ctm gateway`。实测联调结果见 [`docs/memory-evaluation.md`](memory-evaluation.md)。
