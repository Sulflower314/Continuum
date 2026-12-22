# 数据维护

Issue #10 提供本地可重复执行的数据生命周期流程。维护命令只处理用户明确指定的数据目录、备份目录和生成目录。

## 备份

```powershell
ctm maintenance backup `
  --data-dir D:\ContinuumData `
  --backup-root D:\ContinuumBackups `
  --generated-dir D:\Notes\ContinuumGenerated `
  --keep 5 `
  --retention-days 30 `
  --json
```

备份使用 SQLite 在线备份保存 `tasks.db`、`evidence.db`、`memory.db` 和 `timeline.db`。`archive` 目录和生成目录中的文件会复制到同一个备份目录。`manifest.json` 保存每个文件的字节数和 SHA-256，`retention_days` 与 `cleanup_after` 记录备份清理期限。`--keep` 在创建完成后按备份目录数量轮换旧备份。

## 恢复和迁移

```powershell
ctm maintenance restore `
  --backup-dir D:\ContinuumBackups\backup-20261221T120000Z-ab12cd34 `
  --data-dir D:\ContinuumDataRestored `
  --generated-dir D:\Notes\ContinuumGeneratedRestored `
  --json

ctm maintenance migrate --data-dir D:\ContinuumDataRestored --json
```

恢复前会校验清单中的每个文件。恢复过程先写入临时目录，再替换目标目录。目标已有内容时必须使用 `--replace`。恢复完成后会打开全部存在的数据层，触发兼容迁移并返回迁移结果。

## 删除和重新导入

```powershell
ctm maintenance delete `
  --data-dir D:\ContinuumDataRestored `
  --generated-dir D:\Notes\ContinuumGeneratedRestored `
  --confirm DELETE `
  --json
```

删除会移除任务、证据、记忆和时间线数据库，证据档案以及指定的生成视图。命令完成后会逐项确认目标已经不存在。原始会话文件仍可通过 `ctm sessions import` 重新导入，证据索引和档案会重新建立。

## 验收演练

```powershell
ctm maintenance verify --json
```

演练使用临时合成数据覆盖追加导入、损坏 JSON、进程中断后的重试、离线记忆后端、备份轮换、清理期限、任务和原始证据恢复、数据迁移、生成时间线报告、索引和视图删除以及删除后的重新导入。它不会读取或修改真实数据目录，也不会访问外部模型服务。

## 测量

```powershell
ctm maintenance measure `
  --data-dir D:\ContinuumData `
  --generated-dir D:\Notes\ContinuumGenerated `
  --json
```

测量结果包含递归文件字节数和文件数、各数据库记录数、来源覆盖矩阵计数、报告 Token 的 UTF-8 字节估算、接续延迟测量方法和实际推理成本测量方法。当前没有运行日志和供应商账单时，接续延迟与实际推理成本保留为 `null`，结果中同时保留接入后的计算方法。
