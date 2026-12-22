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

## 真实服务边界

Hindsight 适配器针对 v1.3.3 的 `/v1/default/banks/{bank_id}/memories` 和 `/memories/recall` 路径构造请求。写入内容使用审核后的最小事实，采用 `chunks` 模式，并将本地 `memory_id` 放进 metadata。召回结果缺少本地 ID 时会被丢弃。当前仓库使用 Fake 后端验证协议和生命周期，尚未在本机启动 Hindsight、配置模型或完成真实质量实验。
