"""读取本地客户端的用户可见聊天记录。"""

from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

from .common import make_record, parse_json_line


LOCAL_HISTORY_DIRS = {
    "codebuddy": ".codebuddy/projects",
    "workbuddy": ".workbuddy/projects",
    "antigravity": ".gemini/antigravity/brain",
    "antigravity-cli": ".gemini/antigravity-cli/brain",
    "deepseek-harness": ".dsh/sessions",
}

_TEXT_TYPES = {"text", "input_text", "output_text"}
_ZSTD_READ = (
    "const fs = require('node:fs');"
    "const zlib = require('node:zlib');"
    "require('node:stream/promises').pipeline("
    "fs.createReadStream(process.argv[1]), zlib.createZstdDecompress(), process.stdout"
    ").catch(() => { process.exitCode = 1; });"
)


def history_glob(source: str) -> str:
    if source in {"antigravity", "antigravity-cli"}:
        return "transcript.jsonl"
    if source == "deepseek-harness":
        return "session*.jsonl*"
    return "*.jsonl"


def _history_lines(path: Path) -> Iterator[bytes]:
    if path.suffix.casefold() == ".zstd":
        try:
            result = subprocess.run(
                ["node", "-e", _ZSTD_READ, str(path)],
                capture_output=True,
                check=True,
                timeout=30,
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            raise OSError("无法读取已压缩的 DSH 会话") from error
        yield from result.stdout.splitlines()
    else:
        with path.open("rb") as file:
            yield from file


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(
        item["text"] for item in content
        if isinstance(item, dict) and isinstance(item.get("type"), str) and item["type"] in _TEXT_TYPES
        and isinstance(item.get("text"), str)
    )


def _milliseconds(value: Any) -> str | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def _buddy_message(
    row: dict[str, Any], path: Path, source: str, account: str, line: int,
) -> dict[str, Any] | None:
    role = row.get("role")
    if row.get("type") != "message" or role not in ("user", "assistant") or row.get("isMeta"):
        return None
    content = _text(row.get("content"))
    if not content.strip():
        return None
    timestamp = row.get("timestamp")
    return make_record(
        source=source, account=account, workspace=row.get("cwd") or "",
        session_id=row.get("sessionId") or path.stem,
        message_id=row.get("id") or f"line:{line}", role=role,
        content=content, event_time=timestamp if isinstance(timestamp, str) else _milliseconds(timestamp),
        parent_message_id=row.get("parentId"), branch_id=row.get("branchId"),
    )


def _antigravity_message(
    row: dict[str, Any], path: Path, source: str, account: str, line: int,
) -> dict[str, Any] | None:
    kind = row.get("type")
    if kind not in ("USER_INPUT", "PLANNER_RESPONSE"):
        return None
    role = "user" if kind == "USER_INPUT" else "assistant"
    content = row.get("content")
    if not isinstance(content, str) or not content.strip():
        return None
    session_id = (
        path.parents[2].name
        if path.parent.name == "logs" and path.parents[1].name == ".system_generated"
        else path.stem
    )
    step = row.get("step_index")
    message_id = f"step:{step}" if isinstance(step, int) else f"line:{line}"
    return make_record(
        source=source, account=account, workspace=row.get("workspace") or "",
        session_id=session_id, message_id=message_id, role=role, content=content,
        event_time=row.get("created_at"),
    )


def _dsh_message(
    row: dict[str, Any], session: dict[str, Any], account: str, line: int,
) -> dict[str, Any] | None:
    kind = row.get("type")
    if kind not in ("user/message", "assistant/message"):
        return None
    data = row.get("data")
    if not isinstance(data, dict):
        return None
    message = data.get("message") if kind == "assistant/message" else data
    if not isinstance(message, dict):
        return None
    origin = message.get("source")
    provenance = origin.get("kind") if isinstance(origin, dict) else origin
    role = "user" if kind == "user/message" else "assistant"
    if message.get("role") != role or (role == "user" and provenance != "user"):
        return None
    content = _text(message.get("content"))
    if not content.strip():
        return None
    return make_record(
        source="deepseek-harness", account=account, workspace=session.get("cwd") or "",
        session_id=session["id"], message_id=message.get("id") or f"line:{line}",
        role=role, content=content, event_time=_milliseconds(row.get("time")),
    )


def read_history_records(
    path: Path, source: str, account: str, *, lines: Iterable[bytes] | None = None,
) -> Iterator[tuple[int, dict[str, Any] | None]]:
    """产出可见消息的原始行号，无法解析的行以 None 报告。"""
    session: dict[str, Any] = {"id": path.parent.name}
    for line, raw in enumerate(lines if lines is not None else _history_lines(path), start=1):
        if line == 1:
            raw = raw.removeprefix(b"\xef\xbb\xbf")
        row, failed = parse_json_line(raw)
        if failed:
            yield line, None
        if row is None:
            continue
        if source == "deepseek-harness":
            if row.get("type") == "session" and row.get("id"):
                session = row
            record = _dsh_message(row, session, account, line)
        elif source in {"antigravity", "antigravity-cli"}:
            record = _antigravity_message(row, path, source, account, line)
        else:
            record = _buddy_message(row, path, source, account, line)
        if record is not None:
            yield line, record
