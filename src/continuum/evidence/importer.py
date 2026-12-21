"""JSONL 原始证据导入器。"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .models import ImportReport, MessageRecord
from .store import EvidenceStore, utc_now


def _parse_event_time(value: Any, timezone_value: Any, precision: Any) -> tuple[str | None, str | None, str | None]:
    if value is None or value == "":
        return None, None, None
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
        parsed = parsed.replace(tzinfo=timezone.utc)
    event_time = parsed.astimezone(timezone.utc).isoformat(timespec="seconds")
    resolved_timezone = str(timezone_value) if timezone_value else str(parsed.tzinfo)
    return event_time, resolved_timezone, resolved_precision


def _make_record(
    item: dict[str, Any],
    source_path: Path,
    source: str,
    line_number: int,
    imported_at: str,
) -> MessageRecord:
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
    event_time_raw = item.get("event_time", item.get("message_time"))
    event_time, event_timezone, event_precision = _parse_event_time(
        event_time_raw,
        item.get("event_time_timezone"),
        item.get("event_time_precision"),
    )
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
        source_path=str(source_path),
        line_number=line_number,
        imported_at=imported_at,
        raw=dict(item),
    )


def import_jsonl(
    input_path: Path | str,
    archive_dir: Path | str,
    index_db: Path | str,
    *,
    dry_run: bool = False,
    source: str | None = None,
) -> ImportReport:
    """导入一个 UTF-8 JSONL 文件并返回统计报告。"""
    path = Path(input_path)
    source_name = source or path.stem
    files_seen = 1
    sessions: set[tuple[str, str, str, str]] = set()
    messages_seen = 0
    messages_imported = 0
    duplicates = 0
    unknown_time_count = 0
    failed_count = 0
    imported_at = utc_now()

    store = None if dry_run else EvidenceStore(index_db, archive_dir)
    if store is not None:
        store.open()
    try:
        checkpoint = store.get_checkpoint(str(path)) if store is not None else None
        file_size = path.stat().st_size
        start_offset = 0
        start_line = 0
        if checkpoint is not None:
            if checkpoint["completed"] and checkpoint["file_size"] == file_size:
                return ImportReport(1, 0, 0, 0, 0, 0, 0, dry_run)
            if checkpoint["byte_offset"] <= file_size:
                start_offset = int(checkpoint["byte_offset"])
                start_line = int(checkpoint["line_number"])

        with path.open("rb") as handle:
            handle.seek(start_offset)
            line_number = start_line
            while True:
                raw_line = handle.readline()
                if not raw_line:
                    break
                line_number += 1
                if not raw_line.strip():
                    if store is not None:
                        store.set_checkpoint(str(path), handle.tell(), line_number, file_size, False)
                    continue
                messages_seen += 1
                try:
                    item = json.loads(raw_line.decode("utf-8"))
                    if not isinstance(item, dict):
                        raise ValueError("JSONL 每行必须是对象")
                    record = _make_record(item, path, source_name, line_number, imported_at)
                    sessions.add((record.source, record.account, record.workspace, record.session_id))
                    if record.event_time_raw is None:
                        unknown_time_count += 1
                    if not dry_run and store is not None:
                        is_new, is_duplicate = store.save_message(record)
                        record_hash = hashlib.sha256(
                            json.dumps(item, ensure_ascii=False, sort_keys=True).encode("utf-8")
                        ).hexdigest()
                        store.archive_record(record, record_hash)
                        if is_new:
                            messages_imported += 1
                        if is_duplicate:
                            duplicates += 1
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError):
                    failed_count += 1
                finally:
                    if store is not None:
                        store.set_checkpoint(str(path), handle.tell(), line_number, file_size, False)
            if store is not None:
                store.set_checkpoint(str(path), handle.tell(), line_number, file_size, True)
    finally:
        if store is not None:
            store.close()

    return ImportReport(
        files_seen=files_seen,
        sessions_seen=len(sessions),
        messages_seen=messages_seen,
        messages_imported=messages_imported,
        duplicates=duplicates,
        unknown_time_count=unknown_time_count,
        failed_count=failed_count,
        dry_run=dry_run,
    )
