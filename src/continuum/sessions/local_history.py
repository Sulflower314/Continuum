"""读取本地客户端的用户可见聊天记录。"""

from __future__ import annotations

import json
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator
from urllib.parse import unquote, urlparse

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
        flag = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        extra: dict[str, Any] = {"creationflags": flag} if flag else {}
        try:
            result = subprocess.run(
                ["node", "-e", _ZSTD_READ, str(path)],
                capture_output=True,
                check=True,
                timeout=30,
                **extra,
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


_AGY_SUMMARY_CACHE: dict[tuple[Path, float], dict[str, dict[str, str]]] = {}


def _decode_file_uri(uri: str) -> str:
    text = uri.strip()
    if not text:
        return ""
    if text.lower().startswith("file://"):
        parsed = urlparse(text)
        decoded = unquote(parsed.path or "")
        # Windows URI /C:/Users/... -> C:/Users/...
        if len(decoded) >= 3 and decoded[0] == "/" and decoded[2] == ":":
            decoded = decoded[1:]
        return decoded
    return text


def _extract_workspace_from_uris(raw_uris: Any) -> str:
    if not isinstance(raw_uris, str) or not raw_uris.strip():
        return ""
    text = raw_uris.strip()
    try:
        loaded = json.loads(text)
    except json.JSONDecodeError:
        return _decode_file_uri(text)
    if isinstance(loaded, list):
        for item in loaded:
            if isinstance(item, str) and item.strip():
                decoded = _decode_file_uri(item)
                if decoded:
                    return decoded
    elif isinstance(loaded, str):
        return _decode_file_uri(loaded)
    return ""


def _load_antigravity_summaries(base_dir: Path) -> dict[str, dict[str, str]]:
    """只读读取 Antigravity conversation_summaries.db，补齐工作区与子代理父子关系。"""
    db_path = base_dir / "conversation_summaries.db"
    if not db_path.is_file():
        return {}
    try:
        mtime = db_path.stat().st_mtime
    except OSError:
        return {}
    cache_key = (db_path.resolve(), mtime)
    cached = _AGY_SUMMARY_CACHE.get(cache_key)
    if cached is not None:
        return cached

    raw_rows: dict[str, dict[str, str]] = {}
    try:
        con = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            con.execute("PRAGMA query_only = ON")
            rows = con.execute(
                """
                SELECT conversation_id, title, workspace_uris, project_id, agent_name, parent_conversation_id
                FROM conversation_summaries
                """
            ).fetchall()
            for cid, title, ws_uris, proj_id, agent_name, parent_id in rows:
                if not cid:
                    continue
                raw_rows[str(cid)] = {
                    "title": str(title or "").strip(),
                    "workspace": _extract_workspace_from_uris(ws_uris),
                    "project_id": str(proj_id or "").strip(),
                    "agent_name": str(agent_name or "").strip(),
                    "parent_id": str(parent_id or "").strip(),
                }
        finally:
            con.close()
    except sqlite3.Error:
        return {}

    resolved: dict[str, dict[str, str]] = {}
    for cid, info in raw_rows.items():
        workspace = info["workspace"]
        parent_id = info["parent_id"]
        title = info["title"]
        if not workspace and parent_id and parent_id in raw_rows:
            parent_info = raw_rows[parent_id]
            workspace = parent_info["workspace"] or (
                f"Antigravity/{parent_info['title']}" if parent_info["title"] else ""
            )
        if not workspace and title:
            workspace = f"Antigravity/{title}"
        resolved[cid] = {
            "workspace": workspace,
            "title": title,
            "agent_name": info["agent_name"],
            "parent_id": parent_id,
        }
    _AGY_SUMMARY_CACHE[cache_key] = resolved
    return resolved


def _antigravity_meta_for_path(path: Path, session_id: str) -> dict[str, str]:
    if len(path.parents) >= 4 and path.parent.name == "logs" and path.parents[1].name == ".system_generated":
        base_dir = path.parents[4] if len(path.parents) >= 5 and path.parents[3].name == "brain" else None
        if base_dir is not None:
            return _load_antigravity_summaries(base_dir).get(session_id, {})
    return {}


def _antigravity_message(
    row: dict[str, Any],
    path: Path,
    source: str,
    account: str,
    line: int,
    *,
    meta: dict[str, str] | None = None,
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
    info = meta if meta is not None else _antigravity_meta_for_path(path, session_id)
    workspace = row.get("workspace") or info.get("workspace") or ""
    parent_id = info.get("parent_id") or ""
    agent_name = info.get("agent_name") or ""
    parent_message_id = f"parent:{parent_id}" if parent_id else None
    branch_id = f"subagent:{agent_name}" if (parent_id and agent_name) else ("subagent:worker" if parent_id else None)
    return make_record(
        source=source, account=account, workspace=workspace,
        session_id=session_id, message_id=message_id, role=role, content=content,
        event_time=row.get("created_at"),
        parent_message_id=parent_message_id,
        branch_id=branch_id,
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
    effective_path = path
    agy_meta: dict[str, str] | None = None
    if source in {"antigravity", "antigravity-cli"}:
        if lines is None and path.name == "transcript.jsonl":
            full_candidate = path.with_name("transcript_full.jsonl")
            if full_candidate.is_file():
                effective_path = full_candidate
        sid = (
            path.parents[2].name
            if len(path.parents) >= 3 and path.parent.name == "logs" and path.parents[1].name == ".system_generated"
            else path.stem
        )
        agy_meta = _antigravity_meta_for_path(path, sid)
    for line, raw in enumerate(lines if lines is not None else _history_lines(effective_path), start=1):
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
            record = _antigravity_message(row, path, source, account, line, meta=agy_meta)
        else:
            record = _buddy_message(row, path, source, account, line)
        if record is not None:
            yield line, record
