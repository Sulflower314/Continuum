"""会话来源覆盖状态和可审计的覆盖报告。"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import Enum
from typing import Any, Iterable


class CoverageStatus(str, Enum):
    """统一的来源覆盖状态。"""

    COVERED = "covered"
    PARTIAL = "partial"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class CoverageEntry:
    """一个来源在当前工程中的覆盖记录。"""

    source: str
    account_type: str
    version: str
    acquisition: str
    time_granularity: str
    role_and_branch: str
    incremental: str
    status: CoverageStatus
    evidence: str
    source_url: str
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["status"] = self.status.value
        return value


@dataclass(frozen=True)
class CoverageReport:
    """一组来源覆盖记录，供 CLI 和审核文档共用。"""

    entries: tuple[CoverageEntry, ...]

    @classmethod
    def from_entries(cls, entries: Iterable[CoverageEntry]) -> "CoverageReport":
        return cls(tuple(entries))

    def to_dict(self) -> dict[str, Any]:
        counts = {status.value: 0 for status in CoverageStatus}
        for entry in self.entries:
            counts[entry.status.value] += 1
        return {
            "entries": [entry.to_dict() for entry in self.entries],
            "counts": counts,
        }

    def by_source(self, source: str) -> CoverageEntry:
        for entry in self.entries:
            if entry.source == source:
                return entry
        raise KeyError(source)


def _entry(
    source: str,
    status: CoverageStatus,
    account_type: str,
    version: str,
    acquisition: str,
    time_granularity: str,
    role_and_branch: str,
    incremental: str,
    evidence: str,
    source_url: str,
    notes: str = "",
) -> CoverageEntry:
    return CoverageEntry(
        source=source,
        account_type=account_type,
        version=version,
        acquisition=acquisition,
        time_granularity=time_granularity,
        role_and_branch=role_and_branch,
        incremental=incremental,
        status=status,
        evidence=evidence,
        source_url=source_url,
        notes=notes,
    )


DEFAULT_COVERAGE = CoverageReport.from_entries(
    (
        _entry(
            "Codex CLI",
            CoverageStatus.COVERED,
            "本地 CLI，账号以别名记录",
            "Continuum 0.1.0，客户端版本待采样",
            "CODEX_HOME/sessions 和 archived_sessions 下的 JSONL",
            "消息或事件级，支持源时间原文",
            "用户、助手可见文本，保留 parent_message_id 和 branch_id",
            "按来源、账号、文件保存检查点，追加续读，前缀变化时重扫",
            "解析器、导入器和合成测试覆盖角色、时间、稳定 ID、重复导入和增量导入",
            "https://github.com/Sulflower314/Continuum/blob/main/src/continuum/sessions/codex.py",
        ),
        _entry(
            "Claude Code",
            CoverageStatus.COVERED,
            "本地 CLI，账号以别名记录",
            "Continuum 0.1.0，客户端版本待采样",
            "CLAUDE_CONFIG_DIR/projects 下的 JSONL",
            "消息级，支持源时间原文",
            "用户、助手可见文本，保留 parent_message_id 和 branch_id",
            "按来源、账号、文件保存检查点，追加续读，前缀变化时重扫",
            "解析器、导入器和合成测试覆盖角色、时间、稳定 ID、重复导入和增量导入",
            "https://github.com/Sulflower314/Continuum/blob/main/src/continuum/sessions/claude_code.py",
        ),
        _entry(
            "Antigravity",
            CoverageStatus.PARTIAL,
            "个人或组织 Google 账号",
            "桌面端与 CLI，已核对本地 transcript",
            "会话目录中的 transcript.jsonl",
            "可见消息级时间",
            "读取用户输入与模型文本，按步骤编号保留来源",
            "手动归档，本地记录按消息标识去重",
            "已验证本机的可读 transcript，云端会话与分支覆盖待核验",
            "https://antigravity.google/docs/search/",
        ),
        _entry(
            "WorkBuddy",
            CoverageStatus.PARTIAL,
            "腾讯 WorkBuddy 桌面端和企业版账号",
            "5.13.2 本地会话已验证",
            "本机 projects 下的 JSONL；网页或团队导出待核验",
            "消息级时间，零值记为未知",
            "用户与助手可见文本，保留父消息 ID",
            "手动归档，本地记录按消息标识去重",
            "已验证本机的可读会话，未核验其他账号历史覆盖",
            "https://cloud.tencent.com/document/product/1831/134351",
        ),
        _entry(
            "Gemini CLI",
            CoverageStatus.PARTIAL,
            "本地 CLI，按登录方式和项目采样",
            "官方仓库版本待采样，资料核对于 2026-12-22",
            "项目目录下的本地会话和 checkpoint JSON",
            "字段与精度待样本核验",
            "提示、回复和工具记录可见，角色和分支映射待查",
            "自动保存、追加和重写行为待查",
            "官方命令文档说明会话自动保存、resume 和 share，尚无接入适配器",
            "https://github.com/google-gemini/gemini-cli/blob/main/docs/reference/commands.md",
        ),
        _entry(
            "ChatGPT 网页导出",
            CoverageStatus.PARTIAL,
            "个人账号",
            "网页版本未锁定，资料核对于 2026-12-22",
            "Data controls 或 Privacy Portal 申请 ZIP，包含 JSON 会话数据",
            "导出字段与时间精度待样本核验",
            "导入用户和助手可见文本，保留消息树的父节点",
            "手动快照，设置内申请最长可能等待 7 天",
            "ZIP 和带编号的会话 JSON 已通过合成测试，实际导出待核验",
            "https://help.openai.com/en/articles/7260999-exporting-your-chatgpt-history-and-data",
        ),
        _entry(
            "ChatGPT 工作区导出",
            CoverageStatus.UNAVAILABLE,
            "Business、Enterprise、Healthcare 工作区成员",
            "网页版本未锁定，资料核对于 2026-12-22",
            "个人自助导出不适用，需工作区所有者或组织授权渠道",
            "当前接口无法获取",
            "当前接口无法获取",
            "没有自助导出周期",
            "当前项目没有组织授权样本，按现有用户授权范围不能接入",
            "https://help.openai.com/en/articles/7260999-exporting-your-chatgpt-history-and-data",
        ),
        _entry(
            "Claude 网页或 Desktop 导出",
            CoverageStatus.PARTIAL,
            "个人账号，Team 或 Enterprise 需管理员开启",
            "资料核对于 2026-12-22",
            "Settings > Privacy > Export data，邮件下载导出包",
            "导出字段与时间精度待样本核验",
            "对话可导出，编辑和分支字段待查",
            "按需申请，下载链接创建后 24 小时失效",
            "官方说明确认个人用户可导出聊天记录，尚无脱敏导出样本和适配器",
            "https://support.claude.com/en/articles/9450526-export-your-claude-data",
        ),
        _entry(
            "Gemini 网页或 App",
            CoverageStatus.PARTIAL,
            "Google 个人账号，组织账号需管理员设置",
            "网页和 App 版本待采样，资料核对于 2026-12-22",
            "Google Takeout 的 Gemini Apps 数据",
            "活动记录到逐条消息的时间精度待查",
            "提示和回复可导出范围待查，分支待查",
            "单次或定期归档，重叠数据去重待查",
            "官方说明确认 Gemini Apps 数据可以导出，尚无脱敏样本和适配器",
            "https://support.google.com/gemini/answer/16920332",
        ),
        _entry(
            "DeepSeek 网页或 App",
            CoverageStatus.PARTIAL,
            "登录账号，按地区和平台采样",
            "资料核对于 2026-12-22",
            "产品内数据管理导出历史对话",
            "导出字段与时间精度待样本核验",
            "历史对话可导出，分支和附件字段待查",
            "手动导出，周期和增量键待查",
            "官方隐私政策记录了导出历史对话的入口，尚无脱敏导出样本和适配器",
            "https://cdn.deepseek.com/policies/zh-CN/deepseek-privacy-policy.html",
        ),
        _entry(
            "豆包网页或 App",
            CoverageStatus.UNAVAILABLE,
            "消费端登录账号",
            "资料核对于 2026-12-22",
            "当前未确认官方结构化批量导出渠道",
            "当前接口无法获取",
            "当前接口无法获取",
            "当前接口无法获取",
            "没有可复核的官方结构化导出样本，当前统一导入接口暂不接入",
            "https://www.doubao.com/legal/privacy",
        ),
    )
)


def default_coverage_report() -> CoverageReport:
    """返回默认覆盖报告。"""
    return DEFAULT_COVERAGE


CoverageState = CoverageStatus
