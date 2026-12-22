"""本地会话解析器共享的 JSONL 读取与记录规范化工具。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Iterator


def parse_json_line(raw_line: bytes) -> tuple[dict[str, Any] | None, bool]:
    """解析一行 JSONL，返回对象和是否发生解析失败。"""
    stripped = raw_line.strip()
    if not stripped:
        return None, False
    try:
        text = stripped.decode("utf-8")
        item = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, True
    if not isinstance(item, dict):
        return None, True
    return item, False


def iter_json_objects(path: Path | str) -> Iterator[dict[str, Any]]:
    """逐行读取 JSONL，跳过空行、非法 UTF-8、坏 JSON 和非对象行。"""
    with Path(path).open("rb") as handle:
        for raw_line in handle:
            item, failed = parse_json_line(raw_line)
            if not failed and item is not None:
                yield item


def stable_message_id(
    source: str,
    session_id: str,
    role: str,
    content: str,
    event_time: Any,
) -> str:
    """为没有源消息 ID 的记录生成可重复的稳定 ID。"""
    material = "\0".join(
        (
            source,
            session_id,
            role,
            content,
            "" if event_time is None else str(event_time),
        )
    )
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]
    return f"{source}-{digest}"


def unique_message_id(base: str, used: dict[str, int]) -> str:
    """避免同一文件内生成 ID 重复，同时保持追加场景下的顺序稳定。"""
    count = used.get(base, 0) + 1
    used[base] = count
    return base if count == 1 else f"{base}#{count}"


def make_record(
    *,
    source: str,
    account: str,
    workspace: str,
    session_id: str,
    message_id: str,
    role: str,
    content: str,
    event_time: Any,
    parent_message_id: Any = None,
    branch_id: Any = None,
) -> dict[str, Any]:
    """构造可直接交给 continuum.evidence.import_jsonl 的字典。"""
    record = {
        "source": source,
        "account": str(account or ""),
        "workspace": str(workspace or ""),
        "session_id": str(session_id or ""),
        "message_id": str(message_id),
        "role": role,
        "content": content,
        "event_time": None if event_time in (None, "") else str(event_time),
    }
    if parent_message_id not in (None, ""):
        record["parent_message_id"] = str(parent_message_id)
    if branch_id not in (None, ""):
        record["branch_id"] = str(branch_id)
    return record
