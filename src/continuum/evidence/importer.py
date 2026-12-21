"""JSONL 原始证据导入器。"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .models import ImportReport, MessageRecord
from .store import EvidenceStore, _file_prefix_hash, utc_now


def _resolve_timezone(value: Any) -> timezone | ZoneInfo | None:
    if not value:
        return timezone.utc
    text = str(value).strip()
    if text.upper() in {"UTC", "Z"}:
        return timezone.utc
    if len(text) == 6 and text[0] in "+-" and text[3] == ":":
        try:
            offset = timedelta(hours=int(text[1:3]), minutes=int(text[4:6]))
            return timezone(-offset if text[0] == "-" else offset)
        except ValueError:
            return None
    try:
        return ZoneInfo(text)
    except Exception:
        return None


def _parse_event_time(value: Any, timezone_value: Any, precision: Any) -> tuple[str | None, str | None, str | None]:
    if value is None or value == "":
        return None, str(timezone_value) if timezone_value else None, None
    raw = str(value)
    if precision:
        resolved_precision = str(precision)
    elif len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
        resolved_precision = "day"
    else:
        resolved_precision = "second"
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None, str(timezone_value) if timezone_value else None, resolved_precision
    if parsed.tzinfo is None:
        resolved_zone = _resolve_timezone(timezone_value)
        if resolved_zone is None:
            return None, str(timezone_value), resolved_precision
        parsed = parsed.replace(tzinfo=resolved_zone)
    return (
        parsed.astimezone(timezone.utc).isoformat(timespec="seconds"),
        str(timezone_value) if timezone_value else str(parsed.tzinfo),
        resolved_precision,
    )


def _make_record(item: dict[str, Any], source_path: Path, source: str, line_number: int, imported_at: str) -> MessageRecord:
    content = item.get("content")
    if not isinstance(content, str):
        raise ValueError("content 必须是字符串")
    session_id = str(item.get("session_id") or "")
    message_id = str(item.get("message_id") or f"line:{line_number}")
    account = str(item.get("account") or "")
    workspace = str(item.get("workspace") or "")
    resolved_source = str(item.get("source") or source)
    identity = "\0".join((resolved_source, account, workspace, session_id, message_id))
    evidence_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
    content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
    event_time_raw = item.get("event_time")
    message_time_raw = item.get("message_time")
    event_time, event_timezone, event_precision = _parse_event_time(event_time_raw, item.get("event_time_timezone"), item.get("event_time_precision"))
    message_time, message_timezone, message_precision = _parse_event_time(message_time_raw, item.get("message_time_timezone"), item.get("message_time_precision"))
    return MessageRecord(
        evidence_id=evidence_id,
        source=resolved_source,
        account=account,
        workspace=workspace,
        session_id=session_id,
        message_id=message_id,
        role=str(item.get("role") or "unknown"),
        content=content,
        content_hash=content_hash,
        event_time_raw=str(event_time_raw) if event_time_raw is not None else None,
        event_time=event_time,
        event_time_timezone=event_timezone,
        event_time_precision=event_precision,
        message_time_raw=str(message_time_raw) if message_time_raw is not None else None,
        message_time=message_time,
        message_time_timezone=message_timezone,
        message_time_precision=message_precision,
        source_path=str(source_path),
        line_number=line_number,
        imported_at=imported_at,
        raw=dict(item),
    )


def _checkpoint_is_valid(path: Path, checkpoint: Any, file_size: int) -> bool:
    offset = int(checkpoint["byte_offset"])
    return 0 <= offset <= file_size and bool(checkpoint["prefix_hash"]) and _file_prefix_hash(path, offset) == checkpoint["prefix_hash"]


def import_jsonl(input_path: Path | str, archive_dir: Path | str, index_db: Path | str, *, dry_run: bool = False, source: str | None = None) -> ImportReport:
    """导入一个 UTF-8 JSONL 文件并返回统计报告。"""
    path = Path(input_path)
    source_name = source or path.stem
    sessions: set[tuple[str, str, str, str]] = set()
    messages_seen = 0
    messages_imported = 0
    duplicates = 0
    unknown_time_count = 0
    failed_count = 0
    time_values: list[str] = []
    imported_at = utc_now()
    store = None if dry_run else EvidenceStore(index_db, archive_dir)
    if store is not None:
        store.open()
    try:
        checkpoint_key = f"{path.resolve()}|source={source_name}"
        checkpoint = store.get_checkpoint(checkpoint_key) if store is not None else None
        file_size = path.stat().st_size
        start_offset = 0
        start_line = 0
        prefix_hasher = hashlib.sha256()
        if checkpoint is not None and _checkpoint_is_valid(path, checkpoint, file_size):
            if checkpoint["completed"] and checkpoint["file_size"] == file_size:
                return ImportReport(1, 0, 0, 0, 0, 0, 0, dry_run, None, None)
            start_offset = int(checkpoint["byte_offset"])
            start_line = int(checkpoint["line_number"])
            with path.open("rb") as prefix_handle:
                prefix_hasher.update(prefix_handle.read(start_offset))
        with path.open("rb") as handle:
            handle.seek(start_offset)
            line_number = start_line
            while True:
                raw_line = handle.readline()
                if not raw_line:
                    break
                line_number += 1
                prefix_hasher.update(raw_line)
                if not raw_line.strip():
                    if store is not None:
                        store.set_checkpoint(checkpoint_key, handle.tell(), line_number, file_size, False, prefix_hasher.hexdigest())
                    continue
                messages_seen += 1
                try:
                    item = json.loads(raw_line.decode("utf-8"))
                    if not isinstance(item, dict):
                        raise ValueError("JSONL 每行必须是对象")
                    record = _make_record(item, path, source_name, line_number, imported_at)
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError):
                    failed_count += 1
                    if store is not None:
                        store.set_checkpoint(checkpoint_key, handle.tell(), line_number, file_size, False, prefix_hasher.hexdigest())
                    continue
                sessions.add((record.source, record.account, record.workspace, record.session_id))
                if record.event_time is None and record.message_time is None:
                    unknown_time_count += 1
                time_values.extend(value for value in (record.event_time, record.message_time) if value is not None)
                if dry_run:
                    continue
                if store is None:
                    raise RuntimeError("非 dry-run 导入必须打开 EvidenceStore")
                record_hash = hashlib.sha256(json.dumps({"evidence_id": record.evidence_id, "record": item}, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
                if store.has_source_record(record.source_path, record.source, record.evidence_id, record_hash):
                    store.archive_record(record, record_hash)
                    duplicates += 1
                    store.set_checkpoint(checkpoint_key, handle.tell(), line_number, file_size, False, prefix_hasher.hexdigest())
                    continue
                is_new, is_duplicate = store.save_message(record)
                store.archive_record(record, record_hash)
                store.mark_source_record(record, record_hash)
                if is_new:
                    messages_imported += 1
                if is_duplicate:
                    duplicates += 1
                store.set_checkpoint(checkpoint_key, handle.tell(), line_number, file_size, False, prefix_hasher.hexdigest())
            if store is not None:
                store.set_checkpoint(checkpoint_key, handle.tell(), line_number, file_size, True, prefix_hasher.hexdigest())
    finally:
        if store is not None:
            store.close()
    return ImportReport(
        files_seen=1,
        sessions_seen=len(sessions),
        messages_seen=messages_seen,
        messages_imported=messages_imported,
        duplicates=duplicates,
        unknown_time_count=unknown_time_count,
        failed_count=failed_count,
        dry_run=dry_run,
        start_time=min(time_values) if time_values else None,
        end_time=max(time_values) if time_values else None,
    )
