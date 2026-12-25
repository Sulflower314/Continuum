# 一键同步、定时自动同步与 Obsidian 控制面板

`ctm sync` 将多来源会话增量导入、Obsidian 视图刷新、当月时间线月报、每日首次 AI 复盘与系统计划任务整合为统一入口，并在 Obsidian 内提供可直接调整参数的**同步控制面板**（`视图/控制面板.md`）。

## 快速上手

### 1. 初始化配置并生成 Obsidian 控制面板

```powershell
ctm sync init --generated-dir "D:\Notes\MyVault\Continuum" --every 15
```

执行后会在数据目录生成 `sync-config.json`，并在 Obsidian 生成目录创建 `视图/控制面板.md`（同时自动挂入 `00 首页.md` 的快捷导航栏）。

### 2. 在 Obsidian 控制面板中直接调整设置（零插件）

打开 Obsidian 中的 `视图/控制面板.md`，顶部原生 **Properties（属性栏）** 即可直接点开关、改数字和增删来源列表：

| 属性名 | 默认值 | 说明 |
| --- | --- | --- |
| `sync_enabled` | `true` | 自动定时同步总开关（设为 `false` 暂停后台定时同步） |
| `sync_interval_minutes` | `15` | 平常后台自动同步频率（分钟） |
| `sync_on_logon` | `true` | 每天开机登录后延迟 60 秒自动同步一次 |
| `ai_daily_first` | `true` | 每天首次开机/联网同步时自动触发一次 AI 月报复盘；当天后续 15 分钟同步纯离线 |
| `ai_base_url` / `ai_model` | 空 | 任意 OpenAI 兼容接口地址与模型名（API Key 仅通过环境变量 `CONTINUUM_AI_API_KEY` 提供，绝不写入笔记） |
| `ai_command` | 空 | 自定义外部 AI 命令（优先于 HTTP 接口，支持 `stdin` 或 `{prompt_file}`） |
| `auto_backup_daily` | `false` | 每天首次同步时是否顺带做一次在线 SQLite 备份 |
| `sources` | 7 个本地源 | 参与同步的本地客户端清单 |
| `chatgpt_inbox_dir` | 空 | 可选导出收件箱目录：放入新的 ChatGPT 官方导出 ZIP 后自动导入 |
| `timeline_axis` | `event` | 时间线报告轴（`event` 或 `message`） |
| `display_timezone` | 本机时区 | 按日分组与展示时区（如 `Asia/Shanghai`） |

改完后，下次自动同步会自动吸收这些设置并同步更新定时频率；也可以立即运行：

```powershell
ctm sync apply
```

### 3. 一键手动同步

```powershell
# 正常增量同步（若今天尚未跑过 AI 且已配置模型，自动触发今日首次 AI 复盘）
ctm sync

# 强制立刻跑一次 AI 月报复盘
ctm sync --ai-summary

# 纯离线快速同步
ctm sync --no-ai
```

### 4. 安装系统定时任务（每 15 分钟静默同步 + 开机触发）

```powershell
# 注册定时任务（Windows 使用 Task Scheduler + pythonw.exe，无黑框弹窗）
ctm sync schedule install --every 15

# 查询状态 / 立即触发测试 / 卸载
ctm sync schedule status
ctm sync schedule run-now
ctm sync schedule uninstall
```

## 防空转与可靠性设计

- **全来源增量快速跳过**：Codex / Claude Code 使用字节偏移 checkpoint，其余本地源与导出包使用 `(size, mtime_ns)` 快速跳过缓存，未变动的文件毫秒级跳过。
- **无变化不刷版本号**：每 15 分钟同步时，若没有新消息、任务变更或 AI 摘要请求，跳过时间线报告生成，不会刷出无意义的重复月报版本。
- **每日首次 AI 断网自动补跑**：按本地日期 `YYYY-MM-DD` 记录 `last_ai_summary_date`；若开机瞬间尚未联网导致 AI 降级，不锁定今日完成标记，15 分钟后联网会自动补跑成功一次，当天后续同步不再重复消耗模型。
- **跨进程互斥锁**：数据目录内的 `.continuum-sync.lock` 防止定时任务与手动同步撞车。
- **手写保留区**：控制面板正文底部的 `## 个人备注（手写保留区）` 在每次自动刷新时会完整保留。
