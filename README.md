# Continuum

Continuum（连续体）用于连接跨 AI 的工作连续性和个人时间线连续性。命令行简称为 `ctm`。

## 当前阶段

Issue #1 建立可安装的 Python 工程骨架、仓库卫生规则、合成测试夹具约定和架构基线。真实会话、个人档案、数据库、日志和 Obsidian Vault 都不放入源码仓库。

## Windows 开发

需要 Python 3.11 或更高版本。建议在 PowerShell 中创建仓库外的虚拟环境，安装本地项目后运行基础检查。

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python -m pip install --upgrade pip setuptools
.\.venv\Scripts\python -m pip install .
.\.venv\Scripts\ctm --help
.\.venv\Scripts\ctm --version
.\.venv\Scripts\python -m unittest discover -s tests -v
```

如果环境不能联网，需要提前在虚拟环境中提供 `setuptools`，再使用 `--no-index --no-build-isolation --no-deps .` 安装本地项目。

真实数据目录通过 `.env` 中的 `CONTINUUM_DATA_DIR` 约定，并应位于仓库之外。`.env.example` 只提供示例，不包含密钥或个人路径。

## 设计边界

- 原始证据负责保存可复核来源，任务库负责保存当前状态和事件日志。
- 任务事件只引用不可变的 `evidence_ref`，不复制原始对话正文。
- CASS 负责发现会话，Hindsight 负责派生语义记忆，Obsidian 负责生成视图。
- AgentCast 负责执行调度，后续通过 `ctm` 或受控接口访问数据层。

详细架构见 [`docs/architecture.md`](docs/architecture.md)。
