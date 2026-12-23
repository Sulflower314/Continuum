# Continuum 使用说明书

**Continuum 就是给 AI 用的进度本。** 事情做到一半想换 AI，把进度存下来，下一个 AI 可以接着做。

## 平时只用说两句话

**准备换 AI 时**

> 帮我把这件事存到 Continuum。记下做到哪了、还剩什么，然后把任务编号给我。

**打开下一个 AI，把拿到的编号填进去**

> 接手 Continuum 任务「填这里」。先看看上一个 AI 做到哪了，再继续做。做完把结果记回去。

如果下一个 AI 是还没接入的网页聊天，就让前一个 AI 给你一份简短的交接摘要，复制过去就行。

**快速开始**

先按下方步骤完成安装，再把常用的 AI 客户端接到同一个本地任务库。配置完成后，平时用上面两句话就可以跨 AI 接续任务。

<details>
<summary>安装命令和进阶用法</summary>

## 1. 在 Windows 上试一次

需要 Python 3.11 或更新版本。打开 PowerShell，在项目目录安装。已经装好的话，设置 `$ctm` 后就可以开始演练。

```powershell
Set-Location C:\path\to\Continuum
if (-not (Test-Path '.\.venv\Scripts\python.exe')) {
    python -m venv .venv
}
.\.venv\Scripts\python.exe -m pip install '.[gateway]'
$ctm = (Resolve-Path '.\.venv\Scripts\ctm.exe').Path
& $ctm --version
```

下面用一条假任务演练。把这段命令放在同一个 PowerShell 窗口运行，每次都会创建一个新的临时任务库。

```powershell
$ctmDemo = Join-Path ([System.IO.Path]::GetTempPath()) ('continuum-demo-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $ctmDemo | Out-Null
$ctmDb = Join-Path $ctmDemo 'tasks.db'

& $ctm task --db $ctmDb create demo-1 --project-id demo --actor user `
    --goal '核对项目的安装说明' --next-action '核对 Python 版本要求'

& $ctm task --db $ctmDb update demo-1 --expected-revision 1 --actor user `
    --reason '已核对 Python 版本，项目要求 3.11 或以上' `
    --next-action '核对说明里的安装命令是否与 README 一致'

& $ctm task --db $ctmDb handoff demo-1
```

最后一条命令会显示交接记录。`task` 里有目标、状态和下一步，`events` 和 `decisions` 里有已经做过的事。`revision` 是记录的版本号。这次演练中，创建后是第 1 版，写入进度后是第 2 版。

## 2. 让另一个 AI 接手

有本地工具权限的 AI 可以直接运行上面的 `ctm task … handoff` 命令。也可以给 AI 接上 MCP。MCP 就是让 AI 自己读取和填写任务本的接口。

### Codex CLI

在刚才的 PowerShell 窗口运行下面的命令，再开一个新的 Codex CLI 会话。`continuum-demo` 指向刚建的演练库，能读写 `demo` 项目下的任务。

```powershell
codex mcp add continuum-demo -- "$ctm" gateway --db "$ctmDb" `
    mcp --project-id demo --actor codex --allow-write
```

发给 Codex 的话可以这样写。

> 用 Continuum 接手任务 `demo-1`。先用 `handoff_task` 看目标、进度和下一步，再继续做。完成后把检查结果写回同一条任务。碰到版本冲突，先重新读取任务。

演练结束后可用 `codex mcp remove continuum-demo` 移除演练连接。

### DeepSeek Harness、Claude Code 和其他本地客户端

- **DeepSeek Harness（DSH）** 可以通过本机命令写入或读取任务。把 `$ctm` 和 `$ctmDb` 的实际路径和任务编号发给 DSH，告诉它先用 `ctm task --db <数据库路径> handoff demo-1` 读进度，做完一步后用 `task update` 写回结果。若通过外部调度器（如 AgentCast）启动 DSH，需注意命令行工具与桌面端账号可能使用各自独立的模型配置。
- **Claude Code 和其他支持本地 MCP 的客户端** 可以接同一个任务库。下面的例子适合使用 `mcpServers` 配置的客户端。把路径换成自己的，让两个客户端使用同一个 `tasks.db` 和项目 ID，每个客户端填自己的 `--actor`。只需要查看任务时，省略 `--allow-write`。

```json
{
  "mcpServers": {
    "continuum": {
      "command": "C:/path/to/Continuum/.venv/Scripts/ctm.exe",
      "args": [
        "gateway", "--db", "C:/path/to/ContinuumData/tasks.db",
        "mcp", "--project-id", "demo", "--actor", "claude-code", "--allow-write"
      ]
    }
  }
}
```

其他客户端可以用同样的小任务验证，先看能否凭编号读到下一步，再试写入结果。调度桥接与网关配置细节见[本地任务网关](local-task-gateway.md)。

### 网页聊天怎么接手

网页 AI 还没连上 Continuum 时，用 `ctm task --db … handoff …` 读出交接记录。摘出目标、已完成事项、卡点、下一步和需要查的证据，再贴到新聊天。要是网页 AI 做完了，让它把结果写成几句话，由你或已接入的客户端更新本地任务。

## 3. 放到日常使用里

演练结束后，给日常任务选一个固定的数据目录，例如 `D:\ContinuumData`。本地任务库是里面的 `tasks.db`。第一次使用时设置下面的路径，之后让需要交接的客户端都指向这一个文件。

```powershell
$env:CONTINUUM_DATA_DIR = 'D:\ContinuumData'
$ctmDb = Join-Path $env:CONTINUUM_DATA_DIR 'tasks.db'
```

上面的环境变量只对当前 PowerShell 及其启动的程序生效。客户端长期使用时，在配置里填数据库的绝对路径更直观。每个项目用自己的项目 ID，任务库、会话档案和备份放在源码仓库之外。

写进度时，写清能让下一位继续做的内容。比如“安装和启动已验证，卡在测试数据还没到，下一步是拿到示例后核对输出”。做完时补上检查结果，比如通过了哪些测试或用什么方式确认。

## 4. 查历史和看报告

- **导入历史聊天。** Codex CLI、Claude Code、CodeBuddy、WorkBuddy、反重力和 DSH 可以导入本地可见聊天。先用一个你选好的文件预览，查看来源和统计。

  ```powershell
  & $ctm sessions import --source codex --root 'D:\Exports\codex-example.jsonl' --dry-run --json
  ```

  把示例路径换成实际文件，预览确认后去掉 `--dry-run` 才会导入。ChatGPT 先在账号的「数据控制」里导出，再用 `--source chatgpt --root <ZIP 路径>` 预览。其他来源参数见[本地会话接入](../README.md#本地会话接入)和[来源覆盖表](compatibility.md)。

- **在 Obsidian 看任务。** 把生成目录指到 Vault 里专门放 Continuum 页面的子目录，填上要展示的项目 ID。命令会生成任务首页、项目页和任务详情。

  ```powershell
  & $ctm obsidian task-home --db $ctmDb --project-id demo `
      --generated-dir 'D:\Notes\MyVault\Continuum'
  ```

- **生成月报、年报。** 实际导入会话、建好证据库后，就可以生成时间线报告。报告会列出任务和导入记录，标记时间缺失，并保留可以回查的证据编号。下面查询一个示例月份，其他时间范围和版本对比见[时间线报告](timeline.md)。

  ```powershell
  & $ctm timeline report --task-db $ctmDb --period monthly --year 2026 --month 12 `
      --timeline event
  ```

语义记忆审核和备份可以按需再用。真实 Hindsight 召回还需要单独配置和验收。参见[记忆审核](memory.md)和[备份恢复](maintenance.md)。

## 5. 常见问题

| 遇到的情况 | 怎么处理 |
| --- | --- |
| AI 说找不到任务 | 核对任务编号、数据库路径和项目 ID。接手的一方得连到创建任务时用的库。 |
| 看得到任务，写不进去 | 核对该客户端是否配置了 `--allow-write`，以及客户端是否在等待你同意这次写入。 |
| 提示 `revision_conflict` | 任务已有更新，先刷新记录，再决定怎么改。比如你拿着第 3 版提交时，系统已经保存了第 4 版。 |
| DSH 桌面已登录，命令行仍提示 API 密钥无效 | 检查命令行选择的模型提供方配置；账号登录与 API 密钥可能是相互独立的配置项。 |
| 导入聊天后，任务里没有自动更新进展 | 导入的聊天用于日后查原文。交接进度通过任务工具写入，接手前记得更新那条任务。 |

</details>
