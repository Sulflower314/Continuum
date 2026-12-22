"""SQLite 证据索引和 JSONL 档案写入。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from itertools import groupby
from pathlib import Path

from .models import MessageRecord, SearchResult


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class EvidenceStore:
    """管理原始证据索引、版本、档案和导入检查点。"""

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
                message_time_raw TEXT,
                message_time TEXT,
                message_time_timezone TEXT,
                message_time_precision TEXT,
                parent_message_id TEXT,
                branch_id TEXT,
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
                message_time_raw TEXT,
                message_time TEXT,
                message_time_timezone TEXT,
                message_time_precision TEXT,
                parent_message_id TEXT,
                branch_id TEXT,
                source_path TEXT NOT NULL,
                line_number INTEGER NOT NULL,
                imported_at TEXT NOT NULL,
                PRIMARY KEY (evidence_id, version),
                FOREIGN KEY (evidence_id) REFERENCES messages(evidence_id)
            );
            CREATE TABLE IF NOT EXISTS archive_records (
                record_hash TEXT PRIMARY KEY,
                archive_path TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'complete',
                imported_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS source_sequence (
                checkpoint_key TEXT NOT NULL,
                evidence_id TEXT NOT NULL,
                position INTEGER NOT NULL,
                record_hash TEXT NOT NULL,
                line_number INTEGER NOT NULL,
                byte_offset INTEGER NOT NULL,
                pending INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (checkpoint_key, evidence_id, position)
            );
            CREATE INDEX IF NOT EXISTS source_sequence_scan
                ON source_sequence (checkpoint_key, pending, evidence_id, position);
            CREATE INDEX IF NOT EXISTS source_sequence_match
                ON source_sequence (checkpoint_key, evidence_id, pending, record_hash, position);
            CREATE TABLE IF NOT EXISTS import_checkpoints (
                source_path TEXT PRIMARY KEY,
                byte_offset INTEGER NOT NULL,
                line_number INTEGER NOT NULL,
                file_size INTEGER NOT NULL,
                prefix_hash TEXT NOT NULL DEFAULT '',
                completed INTEGER NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                evidence_id UNINDEXED,
                content
            );
            """
        )
        for table, column, definition in (
            ("messages", "message_time_raw", "TEXT"),
            ("messages", "message_time", "TEXT"),
            ("messages", "message_time_timezone", "TEXT"),
            ("messages", "message_time_precision", "TEXT"),
            ("message_versions", "message_time_raw", "TEXT"),
            ("message_versions", "message_time", "TEXT"),
            ("message_versions", "message_time_timezone", "TEXT"),
            ("message_versions", "message_time_precision", "TEXT"),
            ("messages", "parent_message_id", "TEXT"),
            ("messages", "branch_id", "TEXT"),
            ("message_versions", "parent_message_id", "TEXT"),
            ("message_versions", "branch_id", "TEXT"),
            ("import_checkpoints", "prefix_hash", "TEXT NOT NULL DEFAULT ''"),
            ("archive_records", "status", "TEXT NOT NULL DEFAULT 'complete'"),
        ):
            self._add_column_if_missing(table, column, definition)
        self._migrate_source_records_if_needed()
        db.commit()

    def _add_column_if_missing(self, table: str, column: str, definition: str) -> None:
        columns = {row[1] for row in self._db().execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in columns:
            self._db().execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def _migrate_source_records_if_needed(self) -> None:
        db = self._db()
        columns = {row[1] for row in db.execute("PRAGMA table_info(source_records)")}
        if not columns:
            return
        # 旧表累积了每行的历史哈希。按最后写入顺序取每个位置的基线，
        # 只迁移去重信息，已保存的版本和原文保持不变。
        line_expr = "COALESCE(NULLIF(line_number, 0), rowid)" if "line_number" in columns else "rowid"
        keys: dict[str, list[str]] = {}
        for (key,) in db.execute("SELECT source_path FROM import_checkpoints"):
            path = key.rpartition("|source=")[0]
            keys.setdefault(path, []).append(key)
        rows = db.execute(
            f"""
            SELECT source_path, source, evidence_id, {line_expr} AS source_line, record_hash
            FROM source_records WHERE rowid IN (
                SELECT MAX(rowid) FROM source_records
                GROUP BY source_path, source, evidence_id, {line_expr}
            ) ORDER BY source_path, source, evidence_id, source_line
            """
        )
        for (path, source, evidence_id), history in groupby(rows, key=lambda row: row[:3]):
            resolved = str(Path(path).resolve())
            candidates = keys.get(resolved, [])
            key = f"{resolved}|source={source}"
            # 行内 source 可能覆盖了调用方指定的默认来源。
            targets = [key] if key in candidates else candidates
            position, last_hash = 0, None
            for row in history:
                digest = row["record_hash"]
                if digest == last_hash:
                    continue
                position += 1
                db.executemany(
                    "INSERT OR REPLACE INTO source_sequence "
                    "(checkpoint_key, evidence_id, position, record_hash, line_number, byte_offset) "
                    "VALUES (?, ?, ?, ?, ?, 0)",
                    [(target, evidence_id, position, digest, row["source_line"]) for target in targets],
                )
                last_hash = digest
        # 旧缓存没有字节位置，下次读取时重建，并核对之前可能漏掉的原地回改。
        db.execute("UPDATE import_checkpoints SET prefix_hash = ''")
        db.execute("DROP TABLE source_records")

    def get_checkpoint(self, source_path: str) -> sqlite3.Row | None:
        return self._db().execute(
            "SELECT * FROM import_checkpoints WHERE source_path = ?", (source_path,)
        ).fetchone()

    def set_checkpoint(
        self,
        source_path: str,
        byte_offset: int,
        line_number: int,
        file_size: int,
        completed: bool,
        prefix_hash: str | None = None,
    ) -> None:
        if prefix_hash is None:
            prefix_hash = _file_prefix_hash(Path(source_path), byte_offset)
        self._db().execute(
            """
            INSERT INTO import_checkpoints
                (source_path, byte_offset, line_number, file_size, prefix_hash, completed, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_path) DO UPDATE SET
                byte_offset = excluded.byte_offset,
                line_number = excluded.line_number,
                file_size = excluded.file_size,
                prefix_hash = excluded.prefix_hash,
                completed = excluded.completed,
                updated_at = excluded.updated_at
            """,
            (source_path, byte_offset, line_number, file_size, prefix_hash, int(completed), utc_now()),
        )
        self._db().commit()

    def start_rescan(self, key: str, file_size: int) -> None:
        """旧序列等待逐条匹配。新的扫描位置和检查点在同一事务中生效。"""
        self._db().execute("UPDATE source_sequence SET pending = 1 WHERE checkpoint_key = ?", (key,))
        self.set_checkpoint(key, 0, 0, file_size, False, hashlib.sha256(b"").hexdigest())

    def match_source_record(self, key: str, evidence_id: str, digest: str) -> tuple[int, bool]:
        """按单条证据的变化顺序匹配，忽略物理行号以及连续重复的记录。"""
        db = self._db()
        last = db.execute(
            "SELECT position, record_hash FROM source_sequence "
            "WHERE checkpoint_key = ? AND pending = 0 AND evidence_id = ? "
            "ORDER BY position DESC LIMIT 1",
            (key, evidence_id),
        ).fetchone()
        if last is not None and last["record_hash"] == digest:
            return last["position"], True
        position = last["position"] + 1 if last is not None else 1
        # 重导可能删掉了更早的记录。向前匹配尚未处理的旧序列。
        old = db.execute(
            "SELECT position FROM source_sequence "
            "WHERE checkpoint_key = ? AND evidence_id = ? AND pending = 1 "
            "AND record_hash = ? AND position >= ? ORDER BY position LIMIT 1",
            (key, evidence_id, digest, position),
        ).fetchone()
        if old is not None:
            return old["position"], True
        return position, False

    def mark_source_record(
        self, key: str, record: MessageRecord, digest: str, position: int, offset: int, replay: bool,
    ) -> None:
        db = self._db()
        if not replay:
            db.execute(
                "DELETE FROM source_sequence WHERE checkpoint_key = ? AND pending = 1 AND evidence_id = ?",
                (key, record.evidence_id),
            )
        else:
            db.execute(
                "DELETE FROM source_sequence WHERE checkpoint_key = ? AND pending = 1 "
                "AND evidence_id = ? AND position < ?",
                (key, record.evidence_id, position),
            )
            # 只更新当前定位信息，历史版本保留首次导入时的行号。
            db.execute(
                "UPDATE messages SET line_number = ? "
                "WHERE evidence_id = ? AND source_path = ? AND content_hash = ? AND line_number != ?",
                (record.line_number, record.evidence_id, record.source_path, record.content_hash, record.line_number),
            )
        db.execute(
            """
            INSERT OR REPLACE INTO source_sequence
                (checkpoint_key, evidence_id, position, record_hash, line_number, byte_offset)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (key, record.evidence_id, position, digest, record.line_number, offset),
        )
        # 由 set_checkpoint 提交，保证中断重试从同一个位置开始。

    def shortened_sequences(self, key: str) -> list[sqlite3.Row]:
        """旧版本尾部被删减时，恢复最后一条仍在来源中的版本。"""
        # 先查未匹配的尾部，正常追加时不需要遍历已匹配的版本。
        return self._db().execute(
            """
            WITH tails AS (
                SELECT evidence_id, MIN(position) AS position FROM source_sequence
                WHERE checkpoint_key = ? AND pending = 1 GROUP BY evidence_id
            )
            SELECT current.line_number, current.byte_offset FROM tails
            CROSS JOIN source_sequence AS current ON current.checkpoint_key = ?
                AND current.evidence_id = tails.evidence_id AND current.pending = 0
                AND current.position = (
                    SELECT MAX(position) FROM source_sequence
                    WHERE checkpoint_key = current.checkpoint_key
                        AND evidence_id = current.evidence_id AND pending = 0
                )
            WHERE current.position < tails.position
            """,
            (key, key),
        ).fetchall()

    def finish_rescan(self, key: str) -> None:
        self._db().execute("DELETE FROM source_sequence WHERE checkpoint_key = ? AND pending = 1", (key,))

    def save_message(self, record: MessageRecord, *, commit: bool = True) -> tuple[bool, bool]:
        db = self._db()
        existing = db.execute("SELECT * FROM messages WHERE evidence_id = ?", (record.evidence_id,)).fetchone()
        if existing is None:
            db.execute(
                """
                INSERT INTO messages (
                    evidence_id, source, account, workspace, session_id, message_id, role,
                    content_hash, current_version, event_time_raw, event_time, event_time_timezone,
                    event_time_precision, message_time_raw, message_time, message_time_timezone,
                    message_time_precision, parent_message_id, branch_id, source_path, line_number, imported_at, fts_rowid
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (record.evidence_id, record.source, record.account, record.workspace, record.session_id,
                 record.message_id, record.role, record.content_hash, record.event_time_raw, record.event_time,
                 record.event_time_timezone, record.event_time_precision, record.message_time_raw, record.message_time,
                 record.message_time_timezone, record.message_time_precision, record.parent_message_id, record.branch_id,
                 record.source_path, record.line_number, record.imported_at, 0),
            )
            self._insert_version(record, 1)
            cursor = db.execute("INSERT INTO messages_fts (evidence_id, content) VALUES (?, ?)", (record.evidence_id, record.content))
            db.execute("UPDATE messages SET fts_rowid = ? WHERE evidence_id = ?", (cursor.lastrowid, record.evidence_id))
            db.execute(
                """
                INSERT INTO sessions (source, account, workspace, session_id, first_seen_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(source, account, workspace, session_id) DO UPDATE SET last_seen_at = excluded.last_seen_at
                """,
                (record.source, record.account, record.workspace, record.session_id, record.imported_at, record.imported_at),
            )
            if commit:
                db.commit()
            return True, False
        same_metadata = (
            existing["role"] == record.role
            and existing["event_time_raw"] == record.event_time_raw
            and existing["event_time"] == record.event_time
            and existing["event_time_timezone"] == record.event_time_timezone
            and existing["event_time_precision"] == record.event_time_precision
            and existing["message_time_raw"] == record.message_time_raw
            and existing["message_time"] == record.message_time
            and existing["message_time_timezone"] == record.message_time_timezone
            and existing["message_time_precision"] == record.message_time_precision
            and existing["parent_message_id"] == record.parent_message_id
            and existing["branch_id"] == record.branch_id
        )
        if existing["content_hash"] == record.content_hash and same_metadata:
            return False, True
        version = int(existing["current_version"]) + 1
        self._insert_version(record, version)
        db.execute("DELETE FROM messages_fts WHERE rowid = ?", (existing["fts_rowid"],))
        cursor = db.execute("INSERT INTO messages_fts (evidence_id, content) VALUES (?, ?)", (record.evidence_id, record.content))
        db.execute(
            """
            UPDATE messages SET role = ?, content_hash = ?, current_version = ?, event_time_raw = ?, event_time = ?,
                event_time_timezone = ?, event_time_precision = ?, message_time_raw = ?, message_time = ?,
                message_time_timezone = ?, message_time_precision = ?, parent_message_id = ?, branch_id = ?,
                source_path = ?, line_number = ?,
                imported_at = ?, fts_rowid = ? WHERE evidence_id = ?
            """,
            (record.role, record.content_hash, version, record.event_time_raw, record.event_time, record.event_time_timezone,
             record.event_time_precision, record.message_time_raw, record.message_time, record.message_time_timezone,
             record.message_time_precision, record.parent_message_id, record.branch_id, record.source_path,
             record.line_number, record.imported_at, cursor.lastrowid,
             record.evidence_id),
        )
        if commit:
            db.commit()
        return True, False

    def _insert_version(self, record: MessageRecord, version: int) -> None:
        self._db().execute(
            """
            INSERT INTO message_versions (
                evidence_id, version, content_hash, content, event_time_raw, event_time, event_time_timezone,
                event_time_precision, message_time_raw, message_time, message_time_timezone, message_time_precision,
                parent_message_id, branch_id, source_path, line_number, imported_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (record.evidence_id, version, record.content_hash, record.content, record.event_time_raw, record.event_time,
             record.event_time_timezone, record.event_time_precision, record.message_time_raw, record.message_time,
             record.message_time_timezone, record.message_time_precision, record.parent_message_id, record.branch_id,
             record.source_path, record.line_number, record.imported_at),
        )

    def archive_record(
        self,
        record: MessageRecord,
        record_hash: str,
        *,
        raw: dict[str, object] | None = None,
    ) -> bool:
        db = self._db()
        existing = db.execute(
            "SELECT status, archive_path FROM archive_records WHERE record_hash = ?",
            (record_hash,),
        ).fetchone()
        if existing is not None and existing["status"] == "complete":
            return False
        archive_root = self.archive_dir.resolve()
        source_hash = hashlib.sha256(record.source.encode("utf-8")).hexdigest()[:20]
        path = (archive_root / f"source-{source_hash}.jsonl").resolve()
        if path.parent != archive_root:
            raise ValueError("归档路径必须位于 archive_dir 内")

        _truncate_partial_tail(path)
        if existing is not None and existing["status"] == "pending":
            if _archive_contains_hash(path, record_hash):
                db.execute(
                    "UPDATE archive_records SET status = 'complete', archive_path = ?, imported_at = ? WHERE record_hash = ?",
                    (str(path), record.imported_at, record_hash),
                )
                db.commit()
                return False
        else:
            db.execute(
                """
                INSERT INTO archive_records (record_hash, archive_path, status, imported_at)
                VALUES (?, ?, 'pending', ?)
                """,
                (record_hash, str(path), record.imported_at),
            )
            db.commit()
        payload = dict(record.raw if raw is None else raw)
        payload["evidence_id"] = record.evidence_id
        payload["_archive_record_hash"] = record_hash
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
        db.execute(
            "UPDATE archive_records SET status = 'complete', archive_path = ?, imported_at = ? WHERE record_hash = ?",
            (str(path), record.imported_at, record_hash),
        )
        db.commit()
        return True

    def update_source_location(self, record: MessageRecord) -> None:
        """更新当前消息的来源定位，同时保留历史版本中的旧定位。"""
        self._db().execute(
            """
            UPDATE messages SET source_path = ?, line_number = ?, imported_at = ?
            WHERE evidence_id = ? AND content_hash = ?
            """,
            (record.source_path, record.line_number, record.imported_at, record.evidence_id, record.content_hash),
        )
        self._db().commit()

    def search(self, query: str, start_time: str | None = None, end_time: str | None = None, *, source: str | None = None, time_kind: str = "event") -> list[SearchResult]:
        if time_kind not in {"event", "message"}:
            raise ValueError("time_kind 必须是 event 或 message")
        time_column = f"{time_kind}_time"
        rows: list[sqlite3.Row] = []
        fts_conditions: list[str] = []
        fts_parameters: list[str] = []
        if query:
            fts_conditions.append("messages_fts MATCH ?")
            fts_parameters.append(query)
        if source is not None:
            fts_conditions.append("messages.source = ?")
            fts_parameters.append(source)
        if start_time is not None:
            fts_conditions.append(f"messages.{time_column} >= ?")
            fts_parameters.append(start_time)
        if end_time is not None:
            fts_conditions.append(f"messages.{time_column} <= ?")
            fts_parameters.append(end_time)
        if query:
            try:
                rows = self._db().execute(
                    f"""SELECT messages.evidence_id, messages.source, messages.session_id, messages.role,
                        messages_fts.content, messages.event_time, messages.event_time_raw,
                        messages.parent_message_id, messages.branch_id
                        FROM messages_fts JOIN messages ON messages.fts_rowid = messages_fts.rowid
                        WHERE {' AND '.join(fts_conditions)} ORDER BY messages.{time_column} IS NULL, messages.{time_column}, messages.evidence_id""",
                    fts_parameters,
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []
        escaped_query = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like_conditions = ["message_versions.content LIKE ? ESCAPE '\\'"]
        like_parameters: list[str] = [f"%{escaped_query}%"]
        if source is not None:
            like_conditions.append("messages.source = ?")
            like_parameters.append(source)
        if start_time is not None:
            like_conditions.append(f"messages.{time_column} >= ?")
            like_parameters.append(start_time)
        if end_time is not None:
            like_conditions.append(f"messages.{time_column} <= ?")
            like_parameters.append(end_time)
        like_rows = self._db().execute(
            f"""SELECT messages.evidence_id, messages.source, messages.session_id, messages.role,
                message_versions.content, messages.event_time, messages.event_time_raw,
                messages.parent_message_id, messages.branch_id
                FROM messages JOIN message_versions ON message_versions.evidence_id = messages.evidence_id
                AND message_versions.version = messages.current_version
                WHERE {' AND '.join(like_conditions)}
                ORDER BY messages.{time_column} IS NULL, messages.{time_column}, messages.evidence_id""",
            like_parameters,
        ).fetchall()
        by_id = {row["evidence_id"]: row for row in rows}
        by_id.update({row["evidence_id"]: row for row in like_rows})
        ordered = sorted(by_id.values(), key=lambda row: (row["event_time"] is None, row["event_time"] or "", row["evidence_id"]))
        return [SearchResult(**dict(row)) for row in ordered]

    def count_versions(self, evidence_id: str) -> int:
        row = self._db().execute("SELECT COUNT(*) AS count FROM message_versions WHERE evidence_id = ?", (evidence_id,)).fetchone()
        return int(row["count"])

    def count_messages(self) -> int:
        row = self._db().execute("SELECT COUNT(*) AS count FROM messages").fetchone()
        return int(row["count"])


def _file_prefix_hash(path: Path, length: int) -> str:
    return _file_prefix_hasher(path, length).hexdigest()


def _file_prefix_hasher(path: Path, length: int):
    """分块计算前缀哈希，校验通过后可继续累加新行。"""
    digest = hashlib.sha256()
    if length <= 0 or not path.exists():
        return digest
    with path.open("rb") as handle:
        remaining = length
        while remaining:
            chunk = handle.read(min(1024 * 1024, remaining))
            if not chunk:
                break
            digest.update(chunk)
            remaining -= len(chunk)
    return digest


def _truncate_partial_tail(path: Path) -> None:
    """移除 JSONL 文件末尾没有换行结束的残缺记录。"""
    if not path.exists() or path.stat().st_size == 0:
        return
    with path.open("r+b") as handle:
        handle.seek(-1, 2)
        if handle.read(1) == b"\n":
            return
        handle.seek(0)
        data = handle.read()
        boundary = data.rfind(b"\n")
        handle.truncate(max(boundary + 1, 0))


def _archive_contains_hash(path: Path, record_hash: str) -> bool:
    if not path.exists():
        return False
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            try:
                if json.loads(line).get("_archive_record_hash") == record_hash:
                    return True
            except json.JSONDecodeError:
                continue
    return False
