# 时间线报告

Issue #9 的报告读取当前证据索引和任务事件库，并把生成时可用的数据保存为独立版本。报告不会把推测写成事实。

## 时间范围

- `monthly` 使用 `--year` 和 `--month`，范围为该月第一天到下月第一天。
- `annual` 使用 `--year`，范围为该年第一天到下一年第一天。
- 同时提供 `--start` 和 `--end` 时使用自定义范围。两端都按 UTC 归一化，`start` 包含，`end` 不包含。
- `--timeline event` 按来源事件时间排序，`--timeline message` 按消息时间排序。

已知时间必须落在选定范围内。当前时间轴没有可排序时间的证据仍会列入报告的“未知时间与数据缺口”部分。日期级时间保留原始日期和 `event_time_precision` 或 `message_time_precision`。

## 版本与回查

每个时间范围和时间轴组合使用独立的递增版本。报告库保存生成时间、时间范围、时间轴、覆盖摘要、报告正文和输出路径。报告正文里的 evidence ID、任务事件 ID 和证据引用可以回查原始数据层。

```powershell
ctm timeline report --period monthly --year 2026 --month 1 --timeline event
ctm timeline list
ctm timeline compare monthly-2026-01-event-v1 monthly-2026-01-event-v2
```

报告文件位于 Obsidian 生成目录下的 `报告/时间线/`，`00 索引.md` 列出所有已保存版本。手工修改报告或索引后，生成器会拒绝覆盖，避免丢失人工内容。

## 可选 AI 增量摘要

默认情况下，时间线报告完全在本地离线生成，不向外部模型发送任何数据。

如需启用 AI 复盘摘要，可传入 `--ai-summary`，并通过以下任一通用方式接入你偏好的模型（未配置或调用失败时会自动降级为离线确定性摘要）：

- **OpenAI 兼容接口**：设置 `CONTINUUM_AI_BASE_URL`、`CONTINUUM_AI_MODEL`（及可选 `CONTINUUM_AI_API_KEY`），或通过 `--ai-base-url`、`--ai-model` 指定。
- **自定义外部命令**：设置 `CONTINUUM_AI_COMMAND` 或传入 `--ai-command`（通过 `stdin` 或 `{prompt_file}` 接收提示词，并从 `stdout` 返回 JSON）。

> 隐私提示：显式开启 `--ai-summary` 时，工具会将当期部分会话的首尾摘要片段与任务变更说明发送至你配置的模型接口或命令，请按自身隐私要求选择本地模型或受信任的服务。
