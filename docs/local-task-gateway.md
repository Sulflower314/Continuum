# 本地任务网关与 Agent 接续

本地安装网关依赖。仅使用 CLI 管理任务时，继续按 README 安装基础包。

```powershell
python -m pip install ".[gateway]"
```

两个入口使用同一任务数据库。记忆网关额外使用只读证据库和独立的语义记忆库。示例将合成任务放在系统临时目录，真实数据库请显式指定仓库外的路径。调用者配置一个主项目，默认只读，可以显式授权读取整个任务库。

创建时提供项目内唯一的 `request_id`。同一个调用者用原参数重试会拿回同一任务的最新快照。后续操作使用创建响应中的 `task_id`。这个 ID 可直接用于 MCP、HTTP 和本地任务 CLI。已存在的任务继续使用其原有 ID。

## MCP 客户端

Windows 下可将下列进程配置加入支持 MCP stdio 的客户端。将可执行文件和数据库路径换为本机值。每个客户端使用独立的 `--actor`。配置 `--read-all-projects` 后，客户端可以凭编号查询任务库中任一项目的任务。配置 `--allow-write` 后可修改主项目的任务。HTTP 调用者可以通过 `read_all_projects` 设置同样的读取权限。

```json
{
  "mcpServers": {
    "continuum": {
      "command": "C:/path/to/venv/Scripts/ctm.exe",
      "args": [
        "gateway", "--db", "C:/path/outside/repo/tasks.db",
        "mcp", "--project-id", "demo", "--read-all-projects",
        "--actor", "mcp-agent"
      ]
    }
  }
}
```

MCP 通过 stdio 接收调用。应由你控制的客户端配置启动参数，并通过操作系统保护数据库文件。工具不能从请求参数里覆盖身份和项目。

查询结果的 `display_name` 使用 `ctm-<status>-<YYYYMMDDTHHMMSS>-<project_name>-v<revision>`，时间取最后保存的本地时间。`completed` 是已完成，`active` 是正在做，`planned` 是将来要做。项目名里的多个单词用下划线分隔，例如 `ctm-completed-20260101T120000-demo_web-v4`。接续时用 `task_id`。

## 本地 HTTP 客户端

在数据库目录准备调用者 JSON 文件，用进程环境变量传递各自独立的令牌。以下是临时演示，令牌只在该 PowerShell 会话和启动的服务进程中使用。

```powershell
$ctmDemoDir = Join-Path ([System.IO.Path]::GetTempPath()) "continuum-$([guid]::NewGuid())"
New-Item -ItemType Directory -Path $ctmDemoDir -Force | Out-Null
$env:CTM_DEMO_HTTP_TOKEN = python -c "import secrets; print(secrets.token_urlsafe(32))"
@'
[
  {
    "actor": "http-agent",
    "project_id": "demo",
    "can_write": true,
    "token_env": "CTM_DEMO_HTTP_TOKEN"
  }
]
'@ | Set-Content -Encoding UTF8 -LiteralPath (Join-Path $ctmDemoDir "callers.json")
$ctmExe = (Get-Command ctm -CommandType Application).Source
$ctmJob = Start-Job -ArgumentList $ctmExe, $ctmDemoDir -ScriptBlock {
    param($exe, $directory)
    & $exe gateway --db (Join-Path $directory "tasks.db") http --callers (Join-Path $directory "callers.json")
}
```

服务只绑定 `127.0.0.1`，默认端口 `8765`。非浏览器客户端向 `http://127.0.0.1:8765/v1/tasks/<工具名>` 或 `/v1/memory/<工具名>` 发送 UTF-8 JSON POST，使用 `Authorization: Bearer <令牌>`。URL 使用数字地址 `127.0.0.1`。HTTP 接口使用普通 JSON 请求，MCP 客户端使用前面的 stdio 配置。

启用记忆网关时，把 `--evidence-db` 和 `--memory-db` 放在 `gateway` 后面。Hindsight 服务地址可以使用 `--hindsight-url` 或 `CONTINUUM_HINDSIGHT_URL`。MCP 实例还需要显式提供 `--allow-memory`、至少一个 `--memory-scope` 和至少一个 `--memory-purpose`。

```powershell
ctm gateway --db $ctmTasks --evidence-db $ctmEvidence --memory-db $ctmMemory `
  --hindsight-url http://127.0.0.1:8888 mcp --project-id demo --actor memory-agent `
  --allow-memory --memory-scope project:demo --memory-purpose qa
```

MCP 客户端的数据库路径设为 `Join-Path $ctmDemoDir "tasks.db"` 的结果。用 MCP 的 `create_task` 提交 `{"request_id":"demo-1","goal":"核对合成记录"}`，把响应里的 `task_id` 填入 `$ctmTaskId`。HTTP 服务就绪后在同一 PowerShell 读取交接。

```powershell
$ctmTaskId = '<create_task 响应返回的 task_id>'
$ctmHeaders = @{ Authorization = "Bearer $env:CTM_DEMO_HTTP_TOKEN" }
$ctmBody = @{ task_id = $ctmTaskId } | ConvertTo-Json -Compress
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8765/v1/tasks/handoff_task" -Headers $ctmHeaders -ContentType "application/json; charset=utf-8" -Body $ctmBody
Stop-Job -Job $ctmJob
Remove-Job -Job $ctmJob
```

## 工具和交接流程

| 工具 | 常用参数 |
| --- | --- |
| `list_tasks` | 可选 `status`、`limit` |
| `get_task` | `task_id` |
| `create_task` | `request_id`、`goal`，可选 `next_action`、`owner`、`evidence_refs` |
| `update_task` | `task_id`、`expected_revision`，提交字段改动或用 `reason` 记录决策 |
| `transition_task` | `task_id`、`expected_revision`、`to_status`，可选 `reason`、`next_action`、`evidence_refs`。完成时填写 `verification` |
| `handoff_task` | `task_id`，可选 `recent_limit`、`decision_limit`、`decisions_before_revision` |

启用记忆权限后还会出现以下只读工具。

| 工具 | 常用参数 |
| --- | --- |
| `search_messages` | `query`、`scope`、`source`、时间范围、`limit` |
| `get_evidence` | `evidence_id`、可选 `version` 和 `scope` |
| `recall_memory` | `query`、`purpose`、`scope`、`subject_id`、`as_of`、`limit`、`max_tokens` |

1. 第一个客户端调用 `create_task`，将结果中的 `task_id` 交给接续人。用 `update_task` 记录进展和决策，用 `transition_task` 写入阻塞理由和下一步。
2. 第二个客户端调用 `handoff_task`，查看任务、阻塞、下一步、近期事件和决策。以返回的 `task.revision` 作为写入时的 `expected_revision`。
3. 工作恢复后转换为 `in_progress`，完成时提供可复核的验证结果。需要记录用户明确确认时，由用户执行现有的本地 `ctm task transition ... completed --user-confirmed` 命令。
4. 遇到 `revision_conflict` 时，重新读任务与事件，再决定如何调整这次更新。HTTP 返回 409，MCP 工具返回 `isError`。两者都在 `error.actual_revision` 提供最新 revision。只读调用者可以凭编号读取已授权项目的交接，未授权项目返回 `task_not_found`。

网关默认返回最近 20 条决策，`decision_limit` 可设为 1 到 100。需要读更早的决策时，将响应中的 `next_decisions_before_revision` 传作下次调用的 `decisions_before_revision`。`next_decisions_before_revision` 为 `null` 时已读完。每页内部按 revision 升序排列。最近事件的窗口由 `recent_limit` 单独控制。

成功响应正文为 `{"result": ...}`，任务执行失败响应为 `{"error": {"code": "...", "message": "..."}}`。MCP 工具结果在 `structuredContent` 和文本结果中提供相同内容。调用未知 MCP 工具时，服务返回 JSON-RPC 协议错误。

## AgentCast 桥接

在当前 AgentCast 的 ACP 路径中，`session/new` 传入的 MCP 服务器清单为空。切换前由控制方用已授权的客户端获取交接，并在调用 AgentCast 时传入 `task_id` 与必要的任务字段。接续端已配置网关时，可以自行凭 ID 读取最新状态。仅在本机持有数据权限的控制方可用 `ctm task --db <路径> handoff <task_id>` 读取交接。传给模型的上下文应只包含本次任务需要的合成或授权信息。

上例创建任务后，可由控制方用返回的任务 ID 读最新交接，再把必要字段交给下一位 Agent。传入模型的文字来自已审核的任务字段。

```powershell
ctm task --db (Join-Path $ctmDemoDir "tasks.db") handoff $ctmTaskId
```

## 合成演示

运行以下命令，测试会拉起一个官方 MCP stdio 客户端，通过 HTTP 客户端在同一临时库中接续和完成任务。测试覆盖决策、阻塞、下一步、服务重启、项目隔离和过期 revision。

```powershell
python -m unittest discover -s tests -p test_gateway.py -v
```

协议参考 [MCP stdio 规范](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports#stdio) 和 [MCP Python SDK v1](https://github.com/modelcontextprotocol/python-sdk/tree/v1.x)。
