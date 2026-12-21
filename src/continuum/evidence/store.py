"""SQLite 证据索引和 JSONL 档案写入。"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from .models import MessageRecord, SearchResult


def utc_now() -> str:
    """返回带时区的 UTC 时间。"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class EvidenceStore:
    """管理原始证据索引、版本和导入检查点。"""

    def __init__(self, index_path: Path | str, archive_dir: Path | str) -> None:
        self.index_path = Path(index_path)
        self.archive_dir = Path(archive_dir)
        self.connection: sqlite3.Connection | None = None

    def __enter__(self) -> "EvidenceStore":
        self.open()
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        self.close()

    def open(self) -> None:
        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        self.archive_dir.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.index_path, timeout=30)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.execute("PRAGMA busy_timeout = 5000")
        self._create_schema()

    def close(self) -> None:
        if self.connection is not None:
            self.connection.close()
            self.connection = None

    def _db(self) -> sqlite3.Connection:
        if self.connection is None:
            raise RuntimeError("EvidenceStore 尚未打开")
        return self.connection

    def _create_schema(self) -> None:
        db = self._db()
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                source TEXT NOT NULL,
                account TEXT NOT NULL,
                workspace TEXT NOT NULL,
                session_id TEXT NOT NULL,
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                PRIMARY KEY (source, account, workspace, session_id)
            );

            CREATE TABLE IF NOT EXISTS messages (
                evidence_id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                account TEXT NOT NULL,
                workspace TEXT NOT NULL,
                session_id TEXT NOT NULL,
                message_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                current_version INTEGER NOT NULL,
                event_time_raw TEXT,
                event_time TEXT,
                event_time_timezone TEXT,
                event_time_precision TEXT,
                source_path TEXT NOT NULL,
                line_number INTEGER NOT NULL,
                imported_at TEXT NOT NULL,
                fts_rowid INTEGER NOT NULL,
                UNIQUE (source, account, workspace, session_id, message_id)
            );

            CREATE TABLE IF NOT EXISTS message_versions (
                evidence_id TEXT NOT NULL,
                version INTEGER NOT NULL,
                content_hash TEXT NOT NULL,
                content TEXT NOT NULL,
                event_time_raw TEXT,
                event_time TEXT,
                event_time_timezone TEXT,
                event_time_precision TEXT,
                source_path TEXT NOT NULL,
                line_number INTEGER NOT NULL,
                imported_at TEXT NOT NULL,
                PRIMARY KEY (evidence_id, version),
                FOREIGN KEY (evidence_id) REFERENCES messages(evidence_id)
            );

            CREATE TABLE IF NOT EXISTS archive_records (
                record_hash TEXT PRIMARY KEY,
                archive_path TEXT NOT NULL,
                imported_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS import_checkpoints (
                source_path TEXT PRIMARY KEY,
                byte_offset INTEGER NOT NULL,
                line_number INTEGER NOT NULL,
                file_size INTEGER NOT NULL,
                completed INTEGER NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                evidence_id UNINDEXED,
                content
            );
            """
        )
        db.commit()

    def get_checkpoint(self, source_path: str) -> sqlite3.Row | None:
        return self._db().execute(
            "SELECT * FROM import_checkpoints WHERE source_path = ?",
            (source_path,),
        ).fetchone()

    def set_checkpoint(
        self,
        source_path: str,
        byte_offset: int,
        line_number: int,
        file_size: int,
        completed: bool,
    ) -> None:
        db = self._db()
        db.execute(
            """
            INSERT INTO import_checkpoints
                (source_path, byte_offset, line_number, file_size, completed, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_path) DO UPDATE SET
                byte_offset = excluded.byte_offset,
                line_number = excluded.line_number,
                file_size = excluded.file_size,
                completed = excluded.completed,
                updated_at = excluded.updated_at
            """,
            (source_path, byte_offset, line_number, file_size, int(completed), utc_now()),
        )
        db.commit()

    def save_message(self, record: MessageRecord) -> tuple[bool, bool]:
        """保存消息并返回 ``(是否新增版本, 是否重复)``。"""
        db = self._db()
        existing = db.execute(
            "SELECT * FROM messages WHERE evidence_id = ?",
            (record.evidence_id,),
        ).fetchone()
        if existing is None:
            db.execute(
                """
                INSERT INTO messages (
                    evidence_id, source, account, workspace, session_id, message_id,
                    role, content_hash, current_version, event_time_raw, event_time,
                    event_time_timezone, event_time_precision, source_path, line_number,
                    imported_at, fts_rowid
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.evidence_id,
                    record.source,
                    record.account,
                    record.workspace,
                    record.session_id,
                    record.message_id,
                    record.role,
                    record.content_hash,
                    record.event_time_raw,
                    record.event_time,
                    record.event_time_timezone,
                    record.event_time_precision,
                    record.source_path,
                    record.line_number,
                    record.imported_at,
                    0,
                ),
            )
            db.execute(
                """
                INSERT INTO message_versions (
                    evidence_id, version, content_hash, content, event_time_raw,
                    event_time, event_time_timezone, event_time_precision, source_path,
                    line_number, imported_at
                ) VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.evidence_id,
                    record.content_hash,
                    record.content,
                    record.event_time_raw,
                    record.event_time,
                    record.event_time_timezone,
                    record.event_time_precision,
                    record.source_path,
                    record.line_number,
                    record.imported_at,
                ),
            )
            cursor = db.execute(
                "INSERT INTO messages_fts (evidence_id, content) VALUES (?, ?)",
                (record.evidence_id, record.content),
            )
            db.execute(
                "UPDATE messages SET fts_rowid = ? WHERE evidence_id = ?",
                (cursor.lastrowid, record.evidence_id),
            )
            db.execute(
                """
                INSERT INTO sessions
                    (source, account, workspace, session_id, first_seen_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(source, account, workspace, session_id) DO UPDATE SET
                    last_seen_at = excluded.last_seen_at
                """,
                (
                    record.source,
                    record.account,
                    record.workspace,
                    record.session_id,
                    record.imported_at,
                    record.imported_at,
                ),
            )
            db.commit()
            return True, False

        if existing["content_hash"] == record.content_hash:
            return False, True

        version = int(existing["current_version"]) + 1
        db.execute(
            """
            INSERT INTO message_versions (
                evidence_id, version, content_hash, content, event_time_raw,
                event_time, event_time_timezone, event_time_precision, source_path,
                line_number, imported_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record.evidence_id,
                version,
                record.content_hash,
                record.content,
                record.event_time_raw,
                record.event_time,
                record.event_time_timezone,
                record.event_time_precision,
                record.source_path,
                record.line_number,
                record.imported_at,
            ),
        )
        db.execute("DELETE FROM messages_fts WHERE rowid = ?", (existing["fts_rowid"],))
        cursor = db.execute(
            "INSERT INTO messages_fts (evidence_id, content) VALUES (?, ?)",
            (record.evidence_id, record.content),
        )
        db.execute(
            """
            UPDATE messages SET
                role = ?, content_hash = ?, current_version = ?, event_time_raw = ?,
                event_time = ?, event_time_timezone = ?, event_time_precision = ?,
                source_path = ?, line_number = ?, imported_at = ?, fts_rowid = ?
            WHERE evidence_id = ?
            """,
            (
                record.role,
                record.content_hash,
                version,
                record.event_time_raw,
                record.event_time,
                record.event_time_timezone,
                record.event_time_precision,
                record.source_path,
                record.line_number,
                record.imported_at,
                cursor.lastrowid,
                record.evidence_id,
            ),
        )
        db.commit()
        return True, False

    def archive_record(self, record: MessageRecord, record_hash: str) -> bool:
        """将原始 JSON 写入档案，返回是否首次写入。"""
        db = self._db()
        found = db.execute(
            "SELECT 1 FROM archive_records WHERE record_hash = ?", (record_hash,)
        ).fetchone()
        if found is not None:
            return False

        path = self.archive_dir / f"{record.source}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = dict(record.raw)
        payload["evidence_id"] = record.evidence_id
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
        db.execute(
            "INSERT INTO archive_records (record_hash, archive_path, imported_at) VALUES (?, ?, ?)",
            (record_hash, str(path), record.imported_at),
        )
        db.commit()
        return True

    def search(
        self,
        query: str,
        start_time: str | None = None,
        end_time: str | None = None,
    ) -> list[SearchResult]:
        db = self._db()
        conditions = ["messages_fts MATCH ?"]
        parameters: list[str] = [query]
        if start_time is not None:
            conditions.append("messages.event_time >= ?")
            parameters.append(start_time)
        if end_time is not None:
            conditions.append("messages.event_time <= ?")
            parameters.append(end_time)
        rows = db.execute(
            f"""
            SELECT messages.evidence_id, messages.source, messages.session_id,
                   messages.role, messages_fts.content, messages.event_time,
                   messages.event_time_raw
            FROM messages_fts
            JOIN messages ON messages.fts_rowid = messages_fts.rowid
            WHERE {' AND '.join(conditions)}
            ORDER BY messages.event_time IS NULL, messages.event_time, messages.evidence_id
            """,
            parameters,
        ).fetchall()
        if not rows:
            like_parameters = [f"%{query}%"]
            like_conditions = ["message_versions.content LIKE ?"]
            if start_time is not None:
                like_conditions.append("messages.event_time >= ?")
                like_parameters.append(start_time)
            if end_time is not None:
                like_conditions.append("messages.event_time <= ?")
                like_parameters.append(end_time)
            rows = db.execute(
                f"""
                SELECT messages.evidence_id, messages.source, messages.session_id,
                       messages.role, message_versions.content, messages.event_time,
                       messages.event_time_raw
                FROM messages
                JOIN message_versions ON message_versions.evidence_id = messages.evidence_id
                    AND message_versions.version = messages.current_version
                WHERE {' AND '.join(like_conditions)}
                ORDER BY messages.event_time IS NULL, messages.event_time, messages.evidence_id
                """,
                like_parameters,
            ).fetchall()
        return [SearchResult(**dict(row)) for row in rows]

    def count_versions(self, evidence_id: str) -> int:
        row = self._db().execute(
            "SELECT COUNT(*) AS count FROM message_versions WHERE evidence_id = ?",
            (evidence_id,),
        ).fetchone()
        return int(row["count"])

    def count_messages(self) -> int:
        row = self._db().execute("SELECT COUNT(*) AS count FROM messages").fetchone()
        return int(row["count"])
