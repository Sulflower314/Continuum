"""原始证据层使用的数据结构。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class MessageRecord:
    """一条可复核的来源消息。"""

    evidence_id: str
    source: str
    account: str
    workspace: str
    session_id: str
    message_id: str
    role: str
    content: str
    content_hash: str
    event_time_raw: str | None
    event_time: str | None
    event_time_timezone: str | None
    event_time_precision: str | None
    message_time_raw: str | None
    message_time: str | None
    message_time_timezone: str | None
    message_time_precision: str | None
    source_path: str
    line_number: int
    imported_at: str
    raw: dict[str, Any]
    parent_message_id: str | None = None
    branch_id: str | None = None


@dataclass(frozen=True)
class ImportReport:
    """一次导入的可审计统计。"""

    files_seen: int
    sessions_seen: int
    messages_seen: int
    messages_imported: int
    duplicates: int
    unknown_time_count: int
    failed_count: int
    dry_run: bool
    start_time: str | None
    end_time: str | None
    unreadable_files: int = 0
    unauthorized_files: int = 0
    parse_failed_lines: int = 0


@dataclass(frozen=True)
class SearchResult:
    """原文检索结果。"""

    evidence_id: str
    source: str
    session_id: str
    role: str
    content: str
    event_time: str | None
    event_time_raw: str | None
    parent_message_id: str | None = None
    branch_id: str | None = None
