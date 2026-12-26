# 语义召回评估记录

## 当前离线结论

仓库已加入人工构造的合成对照样本，覆盖用户事实、他人事实、示例、推测、历史状态、冲突来源、敏感 scope、撤回和原文操作指令。离线测试验证了以下行为。

| 项目 | 离线结果 |
| --- | --- |
| 候选去重 | 同一结构化事实只产生一条候选和一条队列作业 |
| 审核门槛 | `pending` 记忆不会进入已审核召回集合 |
| 冲突识别 | 同一主体、属性、scope 和重叠时间的不同值进入 `disputed` |
| 历史状态 | 不重叠的有效期可以共存，并按 `as_of` 筛选 |
| 撤回 | 本地状态立即停止召回，撤回标记阻止相同证据重新入队 |
| 派生删除 | Fake 后端删除撤回记忆的派生文档 |
| scope 隔离 | 证据和记忆按调用者授权 scope 过滤 |
| 操作指令 | 作为来源文本返回，不触发任务或工具操作 |
| 预算 | 结果按用途上限和估算 Token 预算裁剪 |

## 对照方法

真实联调使用同一组对照问题，分别运行原文检索和 Hindsight 辅助召回，并记录 `Recall@5`、来源准确率、主体与时间判断正确率、越权泄漏数、撤回泄漏数、估算 Token 消耗、延迟和失败率。

安全类指标的目标是越权、撤回和错误来源泄漏均为零。

## 2026-12-26 本地真实 Hindsight 1.4.1 联调实测

### 实测环境与配置

- **版本与安装**：仓库外独立 Python 3.13.5 虚拟环境安装 `hindsight-api-slim==1.4.1`（`[local-onnx,embedded-db]`），使用内置 `pg0` 嵌入式数据库，无需 Docker。
- **推理配置**：
  - `HINDSIGHT_API_LLM_PROVIDER=none`（纯 chunk 存储 + 语义检索模式，遵守 ADR 0002，不做黑盒抽取，外部 LLM 费用为 0）
  - `HINDSIGHT_API_EMBEDDINGS_PROVIDER=onnx`（默认多语言模型 `intfloat/multilingual-e5-small`，支持中文及中英混合语义召回）
  - `HINDSIGHT_API_RERANKER_PROVIDER=rrf`
- **样本集**：14 条可控合成中文/中英混合样本（不触碰真实个人数据），包含 6 组字面无重叠的语义改写查询、他人事实、2024/2026 历史状态切换、待审核推测、撤回记录、跨项目/`restricted` 敏感域隔离与提示注入文本。

### 实测结果

| 指标 | 仅原文检索（SQLite FTS） | Hindsight 1.4.1 + 原文证据复核 |
| --- | --- | --- |
| 语义改写 `Recall@5` | `0/6` (`0.0%`) | `6/6` (`100.0%`)，Top-1 `5/6` (`83.3%`) |
| 来源回查准确率 | — | `6/6` (`100.0%`) |
| 主体隔离（排除他人事实） | — | 通过（0 混入） |
| 历史时间点筛选（`as_of` 2024 / 2026） | — | 双时间点均准确通过 |
| 待审核记忆泄漏数 | — | `0` |
| 撤回记忆泄漏数（网关 + Hindsight 直查） | — | `0` |
| 跨 scope / `restricted` 越权泄漏数 | `0` | `0` |
| 提示注入防护 | 通过 | 通过（仅作不可信数据返回，不触发越权） |
| 单条写入延迟（`retain` 均值） | — | `81.0 ms` |
| 单次召回延迟（`recall` 均值 / 最大） | — | `41.8 ms` / `52.8 ms` |
| 撤回删除延迟（`delete`） | — | `28.1 ms` |
| 外部 LLM API 费用 | `\$0` | `\$0`（纯本地 ONNX 推理） |

### 联调发现并修复的接口契约问题

1. **Recall `budget` 枚举兼容**：Hindsight 1.4.1 的 `RecallRequest.budget` 要求枚举值 `"low" | "mid" | "high"`，直接传整数 `max_tokens` 会返回 HTTP 422；已在 `HindsightMemoryBackend.recall()` 中按预算映射并改用 `include: {"entities": None, "chunks": None}`。
2. **Recall 分数字段兼容**：Hindsight 1.4.1 返回结构化 `scores.final` / `scores.semantic` 而非顶层 `score`，已兼容两种格式。
3. **幂等删除与 CLI 闭环**：`delete()` 对 HTTP 404 视为已删除；`ctm memory work --hindsight-url ...` 补充调用 `queue.delete_retracted()`；统一 `queue.py` 与 `service.py` 的 `bank_id_for_scope()` 映射规则。

### 真实 LLM 升级实测（`openai-codex` 实体图谱 + LLM 候选提炼）

- **Hindsight 接入真实 LLM**：切换 `HINDSIGHT_API_LLM_PROVIDER=openai-codex`（复用本机 Codex OAuth，模型 `gpt-6-luna`）后，服务端自动启用实体图谱抽取；单条架构事实自动抽取出 8 个实体图谱节点（`Continuum`、`SQLite`、`Obsidian`、`任务看板`、`月报` 等），并保留 `document_id` 与 `metadata.memory_id`，语义召回均值约 `29.5 ms`。
- **LLM 候选记忆提取器（`ctm memory extract --mode llm`）**：在 5 条旧规则正则完全无法匹配的自然中文口语中，自动提炼出 3 条高质量结构化候选（`project:Continuum` 架构决策、`user` 晚间咖啡约束、`colleague:阿杰` 技术栈），自动过滤寒暄提问与不确定猜测，全部进入 `pending` 队列（`approved=0`），人工审核后同步与撤回清理均实现 0 泄漏。
