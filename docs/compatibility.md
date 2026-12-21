# 兼容性记录

| 组合 | 版本或环境 | 已验证内容 | 状态 |
| --- | --- | --- | --- |
| Windows | Windows 11 本地工作区 | Continuum 本地安装、`ctm --help`、`ctm --version` | 已验证 |
| Python | 3.13.5，项目要求 3.11 或更高版本 | 3 条 `unittest` 全部通过 | 已验证 |
| CASS | `v0.11.0` | 上游 Windows x64 发布包和 PowerShell 安装入口已核对 | 上游资料已核对，本地待接入验证 |
| Hindsight | `v1.3.3` | 上游 Windows x86_64、Docker、pip、数据库和模型配置已核对 | 上游资料已核对，本地待接入验证 |
| Obsidian | 未锁定版本 | 只记录生成视图边界 | 待验证 |
| AgentCast | 当前本机环境 | 继续作为 Agent 调度层 | 不属于项目运行时依赖 |

兼容性状态只表示当前验证范围。CASS 和 Hindsight 尚未在本机安装、启动或接入。

## 本地实测结果

以下结果来自 2026-12-21 的主工作区实测。

- 环境为 Windows 11 工作区和 Python 3.13.5。
- `continuum==0.1.0` 已在隔离虚拟环境中本地安装。
- `ctm --help` 和 `ctm --version` 均正常运行。
- `python -m unittest discover -s tests -v` 通过，3 条测试全部通过。
- CASS v0.11.0 和 Hindsight v1.3.3 没有进行本地安装、启动或联调。

## CASS v0.11.0

以下内容来自 [v0.11.0 发布页](https://github.com/Dicklesworthstone/coding_agent_session_search/releases/tag/v0.11.0) 和该版本的官方仓库文件。

- Windows 目标为 x64。发布资产包含 `cass-windows-amd64.zip` 及校验文件。
- 官方提供 `install.ps1`。可以在 PowerShell 中用 `-Version v0.11.0` 锁定版本，安装脚本提供 `-Verify` 参数进行安装后检查。
- 本机没有安装 CASS，也没有验证安装、会话索引、搜索或归档读取。

## Hindsight v1.3.3

以下内容来自 [v1.3.3 发布页](https://github.com/hindsightai/hindsight/releases/tag/v1.3.3) 和 [官方安装文档](https://hindsight.ai/oss/developer/installation)。

- 上游将 Windows x86_64 的 Docker、裸机 pip 和内嵌数据库 pg0 标为支持。项目文档没有把本项目的 Windows 兼容性写成已完成接入。
- Windows 的最小安装路径是 `pip install hindsight-api`，配置 LLM 后运行 `hindsight-api`。也可以使用 Docker 部署。
- Hindsight 需要 PostgreSQL 14 或更高版本和向量扩展用于相似度检索。默认的 pg0 是本地嵌入式 PostgreSQL，适合开发验证。外部数据库通过 `HINDSIGHT_API_DATABASE_URL` 配置，向量扩展通过 `HINDSIGHT_API_VECTOR_EXTENSION` 选择，默认是 pgvector。
- LLM 至少需要配置 `HINDSIGHT_API_LLM_PROVIDER` 和 `HINDSIGHT_API_LLM_API_KEY`，可以用 `HINDSIGHT_API_LLM_MODEL` 指定模型，并用 `HINDSIGHT_API_LLM_BASE_URL` 指定兼容接口。Embedding 和 reranker 分别使用 `HINDSIGHT_API_EMBEDDINGS_PROVIDER` 与 `HINDSIGHT_API_RERANKER_PROVIDER`，也可以接入外部服务。
- 本机没有安装 Hindsight，也没有验证 Docker 镜像、pip 安装、pg0、PostgreSQL 向量扩展或模型下载。

## 来源与验证边界

- 上游资料包括版本发布页、安装文档和配置文档。它们只说明组件自身支持范围和配置方式。
- 本地实测只覆盖 Continuum 的 Python 工程、`ctm` CLI 和合成单元测试，不代表 CASS 或 Hindsight 已经可用。
