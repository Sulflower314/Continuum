"""读取个人 ChatGPT 导出中的用户可见会话，不解压附件或账号资料。"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterator
from zipfile import BadZipFile, ZipFile

from .common import make_record


SOURCE = "chatgpt"
_CONVERSATIONS_FILE = re.compile(r"conversations(?:[-_]?\d+)?\.json", re.IGNORECASE)


def is_conversations_file(name: str) -> bool:
    return _CONVERSATIONS_FILE.fullmatch(name) is not None


def _export_members(path: Path) -> Iterator[tuple[str, bytes]]:
    if path.suffix.casefold() == ".zip":
        with ZipFile(path) as archive:
            for member in archive.infolist():
                if not member.is_dir() and is_conversations_file(PurePosixPath(member.filename).name):
                    with archive.open(member) as file:
                        yield member.filename, file.read()
    else:
        yield path.name, path.read_bytes()


def _message_time(value: Any) -> str | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def _visible_text(message: dict[str, Any]) -> str:
    metadata = message.get("metadata")
    if isinstance(metadata, dict) and metadata.get("is_visually_hidden_from_conversation"):
        return ""
    if message.get("recipient") not in (None, "", "all"):
        return ""
    content = message.get("content")
    if not isinstance(content, dict) or content.get("content_type") not in ("text", "multimodal_text"):
        return ""
    parts = content.get("parts")
    if not isinstance(parts, list):
        return ""
    return "\n".join(part for part in parts if isinstance(part, str) and part)


def _conversation_records(
    conversation: Any, account: str, member: str,
) -> Iterator[dict[str, Any] | None]:
    if not isinstance(conversation, dict):
        yield None
        return
    session_id = conversation.get("id") or conversation.get("conversation_id")
    mapping = conversation.get("mapping")
    if not isinstance(session_id, str) or not session_id or not isinstance(mapping, dict):
        yield None
        return
    for node_id, node in mapping.items():
        if not isinstance(node, dict):
            yield None
            continue
        message = node.get("message")
        if not isinstance(message, dict):
            continue
        author = message.get("author")
        role = author.get("role") if isinstance(author, dict) else None
        if role not in ("user", "assistant"):
            continue
        content = _visible_text(message)
        if not content.strip():
            continue
        parent = node.get("parent")
        parent_node = mapping.get(parent) if isinstance(parent, str) else None
        parent_message = parent_node.get("message") if isinstance(parent_node, dict) else None
        parent_id = (parent_message.get("id") or parent) if isinstance(parent_message, dict) else parent
        record = make_record(
            source=SOURCE, account=account, workspace="", session_id=session_id,
            message_id=message.get("id") or node_id, role=role, content=content,
            event_time=_message_time(message.get("create_time")), parent_message_id=parent_id,
        )
        record["export_member"] = member
        yield record


def read_chatgpt_records(path: Path, account: str) -> Iterator[tuple[int, dict[str, Any] | None]]:
    """读取 ZIP 或单个会话 JSON，保留消息树关系，单独报告无法识别的记录。"""
    found = False
    position = 0
    try:
        for member, contents in _export_members(path):
            found = True
            try:
                conversations = json.loads(contents)
            except (UnicodeDecodeError, ValueError):
                conversations = None
            if not isinstance(conversations, list):
                position += 1
                yield position, None
                continue
            for conversation in conversations:
                for record in _conversation_records(conversation, account, member):
                    position += 1
                    yield position, record
    except (BadZipFile, RuntimeError) as error:
        raise OSError("无法读取 ChatGPT 导出 ZIP") from error
    if not found:
        yield 1, None
