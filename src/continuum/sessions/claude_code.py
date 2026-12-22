"""Claude Code project JSONL 解析器。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterator

from .common import iter_json_objects, make_record, stable_message_id, unique_message_id

SOURCE = "claude-code"

_VISIBLE_TEXT_BLOCKS = {"text", "input_text", "output_text"}


def _first_value(*values: Any) -> Any:
    for value in values:
        if value not in (None, ""):
            return value
    return None


def _extract_claude_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        blocks = [content]
    elif isinstance(content, list):
        blocks = content
    else:
        return ""
    parts: list[str] = []
    for block in blocks:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type") in _VISIBLE_TEXT_BLOCKS:
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
    return "\n".join(part for part in parts if part)


def normalize_claude_record(
    record: dict[str, Any],
    path: Path | str,
    *,
    state: dict[str, str],
    used_ids: dict[str, int],
) -> dict[str, Any] | None:
    """规范化一条 Claude Code 记录，供全量和增量导入共用。"""
    file_path = Path(path)
    session_value = record.get("sessionId") or record.get("session_id")
    if session_value:
        state["session_id"] = str(session_value)
    workspace_value = record.get("cwd") or record.get("workspace")
    if isinstance(workspace_value, str) and workspace_value:
        state["workspace"] = workspace_value

    record_type = record.get("type")
    if record_type not in {"user", "assistant"}:
        return None
    if record.get("isMeta") is True or record.get("toolUseResult") is not None:
        return None

    message = record.get("message")
    if not isinstance(message, dict):
        message = record if "content" in record else {}
    role = message.get("role") or record_type
    normalized_role = str(role).strip().lower() if role is not None else ""
    if normalized_role not in {"user", "assistant"}:
        return None
    content = _extract_claude_text(message.get("content"))
    if not content.strip():
        return None
    timestamp = record.get("timestamp") or message.get("timestamp") or record.get("event_time")
    explicit_id = record.get("uuid") or record.get("message_id") or message.get("id") or record.get("id")
    parent_message_id = _first_value(
        record.get("parent_message_id"), record.get("parentUuid"), record.get("parent_uuid"),
        message.get("parent_message_id"), message.get("parentUuid"), message.get("parent_uuid"),
    )
    branch_id = _first_value(
        record.get("branch_id"), record.get("branchId"), record.get("branch"),
        message.get("branch_id"), message.get("branchId"), message.get("branch"),
    )
    session_id = state["session_id"] or str(record.get("sessionId") or record.get("session_id") or "") or file_path.stem
    workspace = state["workspace"] or str(record.get("cwd") or record.get("workspace") or "")
    if explicit_id is not None and str(explicit_id).strip():
        if record.get("uuid"):
            message_id = str(explicit_id)
        else:
            message_id = unique_message_id(str(explicit_id), used_ids)
    else:
        base_id = stable_message_id(SOURCE, session_id, normalized_role, content, timestamp)
        message_id = unique_message_id(base_id, used_ids)
    return make_record(
        source=SOURCE,
        account="",
        workspace=workspace,
        session_id=session_id,
        message_id=message_id,
        role=normalized_role,
        content=content,
        event_time=timestamp,
        parent_message_id=parent_message_id,
        branch_id=branch_id,
    )


def iter_claude_code_project(path: Path | str, *, account: str = "local") -> Iterator[dict[str, Any]]:
    """解析 Claude Code project JSONL，产出规范化对话消息字典。"""
    state = {"session_id": "", "workspace": ""}
    used_ids: dict[str, int] = {}
    for record in iter_json_objects(path):
        normalized = normalize_claude_record(record, path, state=state, used_ids=used_ids)
        if normalized is not None:
            normalized["account"] = account
            yield normalized
