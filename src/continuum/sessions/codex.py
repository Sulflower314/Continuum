"""Codex CLI rollout JSONL 解析器。"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Iterable, Iterator

from .common import iter_json_objects, make_record, stable_message_id, unique_message_id

SOURCE = "codex"

_VISIBLE_TEXT_BLOCKS = {"input_text", "output_text", "text", "Text"}


def _first_value(*values: Any) -> Any:
    for value in values:
        if value not in (None, ""):
            return value
    return None


def _extract_codex_text(content: Any) -> str:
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


def _update_context(record: dict[str, Any], payload: dict[str, Any], state: dict[str, str]) -> None:
    for value in (payload.get("session_id"), record.get("session_id")):
        if value:
            state["session_id"] = str(value)
    for value in (
        payload.get("cwd"),
        payload.get("workspace"),
        record.get("cwd"),
        record.get("workspace"),
    ):
        if isinstance(value, str) and value:
            state["workspace"] = value
            break


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _timestamps_close(left: Any, right: Any, *, max_diff_seconds: float = 2.0) -> bool:
    if left is None or right is None:
        return False
    if str(left) == str(right):
        return True
    parsed_left = _parse_timestamp(left)
    parsed_right = _parse_timestamp(right)
    if parsed_left is None or parsed_right is None:
        return False
    return abs((parsed_left - parsed_right).total_seconds()) <= max_diff_seconds


def _is_internal_user_message(payload: dict[str, Any]) -> bool:
    metadata = payload.get("internal_chat_message_metadata_passthrough")
    if not isinstance(metadata, dict):
        return False
    kinds = metadata.get("content_item_kinds")
    return isinstance(kinds, list) and bool(kinds) and any(kind != "user.text" for kind in kinds)


def normalize_codex_record(
    record: dict[str, Any],
    path: Path | str,
    *,
    state: dict[str, Any],
    used_ids: dict[str, int],
) -> dict[str, Any] | None:
    """规范化一条 Codex rollout 记录，供全量和增量导入共用。"""
    file_path = Path(path)
    record_type = record.get("type")
    raw_payload = record.get("payload")
    payload = raw_payload if isinstance(raw_payload, dict) else {}

    if record_type == "session_meta":
        meta = payload or record
        session_value = meta.get("id") or meta.get("session_id") or record.get("session_id")
        if session_value:
            state["session_id"] = str(session_value)
        workspace_value = (
            meta.get("cwd")
            or meta.get("workspace")
            or record.get("cwd")
            or record.get("workspace")
        )
        if isinstance(workspace_value, str) and workspace_value:
            state["workspace"] = workspace_value
        return None

    _update_context(record, payload, state)
    role: Any = None
    content_raw: Any = None
    timestamp: Any = None
    explicit_id: Any = None
    parent_message_id: Any = None
    branch_id: Any = None
    is_event_message = False

    if record_type == "response_item":
        if payload.get("type") != "message" or _is_internal_user_message(payload):
            return None
        role = payload.get("role") or record.get("role")
        content_raw = payload.get("content")
        timestamp = record.get("timestamp") or payload.get("timestamp") or record.get("event_time")
        explicit_id = payload.get("message_id") or payload.get("id") or record.get("message_id")
        parent_message_id = _first_value(
            payload.get("parent_message_id"), payload.get("parent_id"), payload.get("parentId"),
            record.get("parent_message_id"), record.get("parent_id"), record.get("parentId"),
        )
        branch_id = _first_value(
            payload.get("branch_id"), payload.get("branchId"), payload.get("branch"),
            record.get("branch_id"), record.get("branchId"), record.get("branch"),
        )
    elif record_type == "event_msg":
        is_event_message = True
        event_type = payload.get("type")
        if event_type in {"user_message", "agent_message"}:
            role = "user" if event_type == "user_message" else "assistant"
            content_raw = payload.get("message") or payload.get("content")
            timestamp = record.get("timestamp") or payload.get("timestamp") or record.get("event_time")
            explicit_id = payload.get("message_id") or payload.get("id") or record.get("message_id")
            parent_message_id = _first_value(
                payload.get("parent_message_id"), payload.get("parent_id"), payload.get("parentId"),
                record.get("parent_message_id"), record.get("parent_id"), record.get("parentId"),
            )
            branch_id = _first_value(
                payload.get("branch_id"), payload.get("branchId"), payload.get("branch"),
                record.get("branch_id"), record.get("branchId"), record.get("branch"),
            )
        elif event_type == "item_completed" and isinstance(payload.get("item"), dict):
            item = payload["item"]
            item_type = str(item.get("type") or "")
            if item_type not in {"UserMessage", "AgentMessage"}:
                return None
            role = "user" if item_type == "UserMessage" else "assistant"
            content_raw = item.get("content") or item.get("message")
            timestamp = record.get("timestamp") or payload.get("timestamp") or record.get("event_time")
            explicit_id = item.get("id") or item.get("message_id") or payload.get("id")
            parent_message_id = _first_value(
                item.get("parent_message_id"), item.get("parent_id"), item.get("parentId"),
                payload.get("parent_message_id"), payload.get("parent_id"), payload.get("parentId"),
            )
            branch_id = _first_value(
                item.get("branch_id"), item.get("branchId"), item.get("branch"),
                payload.get("branch_id"), payload.get("branchId"), payload.get("branch"),
            )
        else:
            return None
    elif record_type == "message":
        role = record.get("role") or payload.get("role")
        content_raw = record.get("content") if "content" in record else payload.get("content")
        timestamp = record.get("timestamp") or payload.get("timestamp") or record.get("event_time")
        explicit_id = record.get("message_id") or record.get("id") or payload.get("id")
        parent_message_id = _first_value(
            record.get("parent_message_id"), record.get("parent_id"), record.get("parentId"),
            payload.get("parent_message_id"), payload.get("parent_id"), payload.get("parentId"),
        )
        branch_id = _first_value(
            record.get("branch_id"), record.get("branchId"), record.get("branch"),
            payload.get("branch_id"), payload.get("branchId"), payload.get("branch"),
        )
    elif payload.get("type") == "message":
        if _is_internal_user_message(payload):
            return None
        role = payload.get("role") or record.get("role")
        content_raw = payload.get("content")
        timestamp = record.get("timestamp") or payload.get("timestamp") or record.get("event_time")
        explicit_id = payload.get("message_id") or payload.get("id") or record.get("message_id")
        parent_message_id = _first_value(
            payload.get("parent_message_id"), payload.get("parent_id"), payload.get("parentId"),
            record.get("parent_message_id"), record.get("parent_id"), record.get("parentId"),
        )
        branch_id = _first_value(
            payload.get("branch_id"), payload.get("branchId"), payload.get("branch"),
            record.get("branch_id"), record.get("branchId"), record.get("branch"),
        )
    else:
        return None

    normalized_role = str(role).strip().lower() if role is not None else ""
    if normalized_role not in {"user", "assistant"}:
        return None
    content = _extract_codex_text(content_raw)
    if not content.strip():
        return None
    previous = state.get("last_visible")
    previous_origin = previous.get("origin") if isinstance(previous, dict) else None
    same_identity = False
    if isinstance(previous, dict) and previous_origin != ("event" if is_event_message else "response"):
        same_identity = (
            previous.get("role") == normalized_role
            and previous.get("content") == content
            and (
                explicit_id is not None
                and previous.get("message_id") == str(explicit_id)
                or _timestamps_close(previous.get("timestamp"), timestamp)
            )
        )
    if same_identity:
        return None

    session_id = state["session_id"] or str(record.get("session_id") or "") or file_path.stem
    workspace = state["workspace"] or str(record.get("cwd") or record.get("workspace") or "")
    if explicit_id is not None and str(explicit_id).strip():
        message_id = str(explicit_id)
    else:
        base_id = stable_message_id(SOURCE, session_id, normalized_role, content, timestamp)
        message_id = unique_message_id(base_id, used_ids)
    state["last_visible"] = {
        "origin": "event" if is_event_message else "response",
        "role": normalized_role,
        "content": content,
        "timestamp": str(timestamp) if timestamp is not None else None,
        "message_id": message_id,
    }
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


def iter_codex_rollout(path: Path | str, *, account: str = "local") -> Iterator[dict[str, Any]]:
    """解析 Codex CLI rollout JSONL，产出规范化对话消息字典。"""
    state: dict[str, Any] = {"session_id": "", "workspace": ""}
    used_ids: dict[str, int] = {}
    for record in iter_json_objects(path):
        normalized = normalize_codex_record(
            record,
            path,
            state=state,
            used_ids=used_ids,
        )
        if normalized is not None:
            normalized["account"] = account
            yield normalized


_STATE_DB_RE = re.compile(r"^state_(\d+)\.sqlite$", re.IGNORECASE)


def is_codex_history_sqlite(path: Path | str) -> bool:
    """判断路径是否为 Codex 本地 thread_history SQLite 数据库。"""
    file_path = Path(path)
    return (
        file_path.suffix.lower() in {".sqlite", ".db"}
        and file_path.name.lower().startswith("thread_history")
    )


def _load_codex_thread_workspaces(codex_dir: Path) -> dict[str, str]:
    """从同目录最新 state_*.sqlite 中只读加载 thread_id -> cwd 映射。"""
    candidates: list[tuple[int, Path]] = []
    if codex_dir.is_dir():
        for entry in codex_dir.iterdir():
            match = _STATE_DB_RE.fullmatch(entry.name)
            if match and entry.is_file():
                candidates.append((int(match.group(1)), entry))
    if not candidates:
        return {}
    candidates.sort(key=lambda item: item[0], reverse=True)
    state_path = candidates[0][1]
    workspaces: dict[str, str] = {}
    try:
        uri = state_path.resolve().as_uri() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            con.execute("PRAGMA query_only = ON")
            for thread_id, cwd in con.execute("SELECT id, cwd FROM threads").fetchall():
                if thread_id and isinstance(cwd, str) and cwd.strip():
                    workspaces[str(thread_id)] = cwd.strip()
        finally:
            con.close()
    except sqlite3.Error:
        return {}
    return workspaces


def _ms_to_iso_utc(value: Any) -> str | None:
    if value is None:
        return None
    try:
        ms = int(value)
    except (TypeError, ValueError):
        return None
    if ms <= 0:
        return None
    dt = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def iter_codex_sqlite_history(
    path: Path | str,
    *,
    account: str = "local",
    skip_session_ids: Iterable[str] = (),
) -> Iterator[dict[str, Any]]:
    """只读解析 Codex thread_history_*.sqlite，补齐已被清理 rollout JSONL 的历史对话。"""
    sqlite_path = Path(path).expanduser().resolve()
    skipped = {str(sid) for sid in skip_session_ids if str(sid)}
    workspaces = _load_codex_thread_workspaces(sqlite_path.parent)
    uri = sqlite_path.as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=5)
    try:
        con.execute("PRAGMA query_only = ON")
        tables = {
            row[0]
            for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "thread_items" not in tables:
            return
        rows = con.execute(
            """
            SELECT thread_id, turn_id, item_id, item_type, created_at_ms, item_json
            FROM thread_items
            WHERE item_type IN ('userMessage', 'agentMessage')
            ORDER BY thread_id, rollout_ordinal, created_at_ms, item_id
            """
        ).fetchall()
    finally:
        con.close()

    used_ids_by_thread: dict[str, dict[str, int]] = {}
    for thread_id, turn_id, item_id, item_type, created_at_ms, item_json in rows:
        sid = str(thread_id or "").strip()
        if not sid or sid in skipped:
            continue
        try:
            payload = json.loads(item_json) if isinstance(item_json, str) else {}
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        if item_type == "userMessage":
            role = "user"
            content = _extract_codex_text(payload.get("content"))
        else:
            role = "assistant"
            content = _extract_codex_text(payload.get("text") or payload.get("content"))
        if not content.strip():
            continue
        timestamp = _ms_to_iso_utc(created_at_ms)
        turn_part = str(turn_id or "")
        item_part = str(item_id or payload.get("id") or "")
        if item_part:
            base_id = f"sqlite:{turn_part}:{item_part}" if turn_part else f"sqlite:{item_part}"
        else:
            base_id = stable_message_id(SOURCE, sid, role, content, timestamp)
        thread_used = used_ids_by_thread.setdefault(sid, {})
        message_id = unique_message_id(base_id, thread_used)
        yield make_record(
            source=SOURCE,
            account=account,
            workspace=workspaces.get(sid, ""),
            session_id=sid,
            message_id=message_id,
            role=role,
            content=content,
            event_time=timestamp,
        )
