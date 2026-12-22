"""语义记忆的 SQLite 事实登记、审核和单一提取队列。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from .models import CandidateStatus, ExtractionCandidate, MemoryStatus, SemanticMemory


APPLICATION_ID = 0x43544D4D
DATABASE_VERSION = 1


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class MemoryStoreError(Exception):
    pass


class MemoryNotFoundError(MemoryStoreError):
    pass


class MemoryRevisionConflictError(MemoryStoreError):
    def __init__(self, expected_revision: int, actual_revision: int) -> None:
        super().__init__("记忆版本已变化，请重新读取后再审核")
        self.expected_revision = expected_revision
        self.actual_revision = actual_revision


class MemoryStore:
    """保存可审核的本地记忆，Hindsight 只是该库的可重建下游。"""

    def __init__(self, database: Path | str) -> None:
        self.database = Path(database)
        self.connection: sqlite3.Connection | None = None

    def __enter__(self) -> "MemoryStore":
        self.open()
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        self.close()

    def open(self) -> None:
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.database, timeout=30)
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
            raise RuntimeError("MemoryStore 尚未打开")
        return self.connection

    def _create_schema(self) -> None:
        db = self._db()
        application_id = int(db.execute("PRAGMA application_id").fetchone()[0])
        if application_id not in (0, APPLICATION_ID):
            raise MemoryStoreError("数据库不是 Continuum 语义记忆库")
        if application_id == 0:
            db.execute(f"PRAGMA application_id = {APPLICATION_ID}")
        version = int(db.execute("PRAGMA user_version").fetchone()[0])
        if version not in (0, DATABASE_VERSION):
            raise MemoryStoreError(f"不支持的语义记忆库版本: {version}")
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS memories (
                memory_id TEXT PRIMARY KEY,
                fingerprint TEXT NOT NULL UNIQUE,
                content TEXT NOT NULL,
                subject TEXT NOT NULL,
                predicate TEXT NOT NULL,
                value TEXT NOT NULL,
                kind TEXT NOT NULL,
                scope TEXT NOT NULL,
                sensitivity TEXT NOT NULL,
                confidence REAL NOT NULL,
                valid_from TEXT,
                valid_to TEXT,
                status TEXT NOT NULL,
                revision INTEGER NOT NULL,
                hindsight_ref TEXT,
                supersedes_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                review_reason TEXT
            );
            CREATE INDEX IF NOT EXISTS memories_recall
                ON memories(status, scope, subject, valid_from, valid_to);
            CREATE TABLE IF NOT EXISTS memory_evidence (
                memory_id TEXT NOT NULL,
                evidence_id TEXT NOT NULL,
                evidence_version INTEGER NOT NULL,
                PRIMARY KEY(memory_id, evidence_id, evidence_version),
                FOREIGN KEY(memory_id) REFERENCES memories(memory_id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS memory_evidence_lookup
                ON memory_evidence(evidence_id, evidence_version);
            CREATE TABLE IF NOT EXISTS memory_candidates (
                candidate_id TEXT PRIMARY KEY,
                fingerprint TEXT NOT NULL UNIQUE,
                content TEXT NOT NULL,
                subject TEXT NOT NULL,
                predicate TEXT NOT NULL,
                value TEXT NOT NULL,
                kind TEXT NOT NULL,
                scope TEXT NOT NULL,
                sensitivity TEXT NOT NULL,
                confidence REAL NOT NULL,
                valid_from TEXT,
                valid_to TEXT,
                evidence_ids TEXT NOT NULL,
                evidence_versions TEXT NOT NULL,
                source_role TEXT NOT NULL,
                status TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                lease_until TEXT,
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS memory_jobs (
                job_id TEXT PRIMARY KEY,
                candidate_id TEXT NOT NULL UNIQUE,
                dedupe_key TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                lease_until TEXT,
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(candidate_id) REFERENCES memory_candidates(candidate_id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS memory_jobs_ready
                ON memory_jobs(status, lease_until, created_at);
            CREATE TABLE IF NOT EXISTS memory_reviews (
                review_id TEXT PRIMARY KEY,
                memory_id TEXT NOT NULL,
                action TEXT NOT NULL,
                actor TEXT NOT NULL,
                reason TEXT,
                expected_revision INTEGER NOT NULL,
                result_revision INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY(memory_id) REFERENCES memories(memory_id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS memory_tombstones (
                target_type TEXT NOT NULL,
                target_key TEXT NOT NULL,
                scope TEXT NOT NULL,
                reason TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY(target_type, target_key, scope)
            );
            CREATE TABLE IF NOT EXISTS memory_sync_jobs (
                job_id TEXT PRIMARY KEY,
                memory_id TEXT NOT NULL,
                revision INTEGER NOT NULL,
                action TEXT NOT NULL,
                status TEXT NOT NULL,
                backend TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY(memory_id) REFERENCES memories(memory_id) ON DELETE CASCADE
            );
            """
        )
        self._add_column_if_missing("memories", "supersedes_id", "TEXT")
        if version == 0:
            db.execute(f"PRAGMA user_version = {DATABASE_VERSION}")
        db.commit()

    def _add_column_if_missing(self, table: str, column: str, definition: str) -> None:
        columns = {row[1] for row in self._db().execute(f"PRAGMA table_info({table})")}
        if column not in columns:
            self._db().execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def enqueue_candidate(
        self,
        *,
        content: str,
        subject: str,
        predicate: str,
        value: str,
        kind: str,
        scope: str,
        sensitivity: str,
        confidence: float,
        valid_from: str | None,
        valid_to: str | None,
        evidence_ids: Iterable[str],
        evidence_versions: Iterable[int],
        source_role: str,
    ) -> str | None:
        ids = tuple(dict.fromkeys(evidence_ids))
        versions = tuple(evidence_versions)
        if not ids or len(ids) != len(versions):
            raise ValueError("候选记忆必须关联等长的 evidence_id 和版本")
        fingerprint = _fingerprint(subject, predicate, value, kind, scope, valid_from, valid_to)
        db = self._db()
        if self._is_tombstoned(db, "fingerprint", fingerprint, scope):
            return None
        if any(self._is_tombstoned(db, "evidence", evidence_id, scope) for evidence_id in ids):
            return None
        existing = db.execute("SELECT candidate_id FROM memory_candidates WHERE fingerprint = ?", (fingerprint,)).fetchone()
        if existing is not None:
            return str(existing[0])
        memory = db.execute("SELECT memory_id FROM memories WHERE fingerprint = ?", (fingerprint,)).fetchone()
        if memory is not None:
            return str(memory[0])
        now = utc_now()
        candidate_id = f"cand-{uuid.uuid4().hex}"
        try:
            db.execute(
                """
                INSERT INTO memory_candidates (
                    candidate_id, fingerprint, content, subject, predicate, value, kind, scope,
                    sensitivity, confidence, valid_from, valid_to, evidence_ids, evidence_versions,
                    source_role, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)
                """,
                (candidate_id, fingerprint, content, subject, predicate, value, kind, scope,
                 sensitivity, confidence, valid_from, valid_to, json.dumps(ids), json.dumps(versions),
                 source_role, now, now),
            )
            db.execute(
                """
                INSERT INTO memory_jobs (job_id, candidate_id, dedupe_key, status, created_at, updated_at)
                VALUES (?, ?, ?, 'queued', ?, ?)
                """,
                (f"job-{uuid.uuid4().hex}", candidate_id, fingerprint, now, now),
            )
        except sqlite3.IntegrityError:
            db.rollback()
            row = db.execute("SELECT candidate_id FROM memory_candidates WHERE fingerprint = ?", (fingerprint,)).fetchone()
            if row is None:
                raise
            return str(row[0])
        db.commit()
        return candidate_id

    def claim_next_candidate(self, lease_seconds: int = 60) -> ExtractionCandidate | None:
        db = self._db()
        now = utc_now()
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            """
            SELECT c.*, j.job_id, j.status AS job_status, j.attempts AS job_attempts
            FROM memory_jobs AS j JOIN memory_candidates AS c ON c.candidate_id = j.candidate_id
            WHERE j.status = 'queued' OR (j.status = 'processing' AND j.lease_until < ?)
            ORDER BY j.created_at, j.job_id LIMIT 1
            """,
            (now,),
        ).fetchone()
        if row is None:
            db.commit()
            return None
        lease_until = _lease_time(lease_seconds)
        attempts = int(row["job_attempts"]) + 1
        db.execute(
            "UPDATE memory_jobs SET status = 'processing', attempts = ?, lease_until = ?, updated_at = ?, error = NULL WHERE job_id = ?",
            (attempts, lease_until, now, row["job_id"]),
        )
        db.execute(
            "UPDATE memory_candidates SET status = 'processing', attempts = ?, lease_until = ?, updated_at = ?, error = NULL WHERE candidate_id = ?",
            (attempts, lease_until, now, row["candidate_id"]),
        )
        db.commit()
        return _candidate_from_row(row, status=CandidateStatus.PROCESSING, attempts=attempts, updated_at=now)

    def finish_candidate(self, candidate_id: str, *, status: CandidateStatus, error: str | None = None) -> None:
        if status not in {CandidateStatus.READY, CandidateStatus.REJECTED, CandidateStatus.FAILED, CandidateStatus.QUEUED}:
            raise ValueError("无效的队列完成状态")
        now = utc_now()
        db = self._db()
        db.execute(
            "UPDATE memory_candidates SET status = ?, lease_until = NULL, error = ?, updated_at = ? WHERE candidate_id = ?",
            (status.value, error, now, candidate_id),
        )
        db.execute(
            "UPDATE memory_jobs SET status = ?, lease_until = NULL, error = ?, updated_at = ? WHERE candidate_id = ?",
            (status.value, error, now, candidate_id),
        )
        db.commit()

    def get_candidate(self, candidate_id: str) -> ExtractionCandidate:
        row = self._db().execute("SELECT * FROM memory_candidates WHERE candidate_id = ?", (candidate_id,)).fetchone()
        if row is None:
            raise MemoryNotFoundError(candidate_id)
        return _candidate_from_row(row)

    def create_memory_from_candidate(
        self,
        candidate_id: str,
        *,
        hindsight_ref: str | None = None,
        status: MemoryStatus = MemoryStatus.PENDING,
    ) -> SemanticMemory:
        candidate = self.get_candidate(candidate_id)
        db = self._db()
        existing = db.execute("SELECT memory_id FROM memories WHERE fingerprint = ?", (candidate.fingerprint,)).fetchone()
        if existing is not None:
            self.finish_candidate(candidate_id, status=CandidateStatus.READY)
            return self.get_memory(str(existing[0]))
        conflict = self._has_conflict(candidate)
        if conflict:
            status = MemoryStatus.DISPUTED
        now = utc_now()
        memory_id = f"mem-{uuid.uuid4().hex}"
        db.execute(
            """
            INSERT INTO memories (
                memory_id, fingerprint, content, subject, predicate, value, kind, scope, sensitivity,
                confidence, valid_from, valid_to, status, revision, hindsight_ref, supersedes_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (memory_id, candidate.fingerprint, candidate.content, candidate.subject, candidate.predicate,
             candidate.value, candidate.kind, candidate.scope, candidate.sensitivity, candidate.confidence,
             candidate.valid_from, candidate.valid_to, status.value, 1, hindsight_ref, None, now, now),
        )
        db.executemany(
            "INSERT INTO memory_evidence (memory_id, evidence_id, evidence_version) VALUES (?, ?, ?)",
            [(memory_id, evidence_id, version) for evidence_id, version in zip(candidate.evidence_ids, candidate.evidence_versions)],
        )
        self.finish_candidate(candidate_id, status=CandidateStatus.READY)
        db.execute(
            "INSERT INTO memory_sync_jobs (job_id, memory_id, revision, action, status, backend, created_at) VALUES (?, ?, ?, 'retain', 'queued', 'hindsight', ?)",
            (f"sync-{uuid.uuid4().hex}", memory_id, 1, now),
        )
        db.commit()
        return self.get_memory(memory_id)

    def correct_memory(
        self,
        memory_id: str,
        *,
        content: str,
        value: str,
        actor: str,
        reason: str,
        expected_revision: int,
        valid_from: str | None = None,
        valid_to: str | None = None,
    ) -> SemanticMemory:
        db = self._db()
        db.execute("BEGIN IMMEDIATE")
        old = db.execute("SELECT * FROM memories WHERE memory_id = ?", (memory_id,)).fetchone()
        if old is None:
            db.rollback()
            raise MemoryNotFoundError(memory_id)
        if int(old["revision"]) != expected_revision:
            db.rollback()
            raise MemoryRevisionConflictError(expected_revision, int(old["revision"]))
        next_valid_from = old["valid_from"] if valid_from is None else valid_from
        next_valid_to = old["valid_to"] if valid_to is None else valid_to
        fingerprint = _fingerprint(old["subject"], old["predicate"], value, old["kind"], old["scope"], next_valid_from, next_valid_to)
        if db.execute("SELECT 1 FROM memories WHERE fingerprint = ?", (fingerprint,)).fetchone() is not None:
            db.rollback()
            raise ValueError("修正后的事实已经存在")
        now = utc_now()
        old_revision = expected_revision + 1
        db.execute(
            "UPDATE memories SET status = 'superseded', revision = ?, updated_at = ?, review_reason = ? WHERE memory_id = ?",
            (old_revision, now, reason, memory_id),
        )
        db.execute(
            "INSERT INTO memory_reviews (review_id, memory_id, action, actor, reason, expected_revision, result_revision, created_at) VALUES (?, ?, 'supersede', ?, ?, ?, ?, ?)",
            (f"review-{uuid.uuid4().hex}", memory_id, actor, reason, expected_revision, old_revision, now),
        )
        new_id = f"mem-{uuid.uuid4().hex}"
        db.execute(
            """
            INSERT INTO memories (
                memory_id, fingerprint, content, subject, predicate, value, kind, scope, sensitivity,
                confidence, valid_from, valid_to, status, revision, hindsight_ref, supersedes_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 1, NULL, ?, ?, ?)
            """,
            (new_id, fingerprint, content, old["subject"], old["predicate"], value, old["kind"], old["scope"],
             old["sensitivity"], old["confidence"], next_valid_from, next_valid_to, memory_id, now, now),
        )
        evidence = db.execute(
            "SELECT evidence_id, evidence_version FROM memory_evidence WHERE memory_id = ? ORDER BY evidence_id, evidence_version",
            (memory_id,),
        ).fetchall()
        db.executemany(
            "INSERT INTO memory_evidence (memory_id, evidence_id, evidence_version) VALUES (?, ?, ?)",
            [(new_id, row["evidence_id"], row["evidence_version"]) for row in evidence],
        )
        db.execute(
            "INSERT INTO memory_sync_jobs (job_id, memory_id, revision, action, status, backend, created_at) VALUES (?, ?, 1, 'retain', 'queued', 'hindsight', ?)",
            (f"sync-{uuid.uuid4().hex}", new_id, now),
        )
        db.commit()
        return self.get_memory(new_id)

    def list_memories(self, status: MemoryStatus | None = None) -> list[SemanticMemory]:
        query = "SELECT * FROM memories"
        values: tuple[object, ...] = ()
        if status is not None:
            query += " WHERE status = ?"
            values = (status.value,)
        query += " ORDER BY created_at, memory_id"
        return [self._memory_from_row(row) for row in self._db().execute(query, values)]

    def get_memory(self, memory_id: str) -> SemanticMemory:
        row = self._db().execute("SELECT * FROM memories WHERE memory_id = ?", (memory_id,)).fetchone()
        if row is None:
            raise MemoryNotFoundError(memory_id)
        return self._memory_from_row(row)

    def review_memory(
        self,
        memory_id: str,
        *,
        action: str,
        actor: str,
        reason: str,
        expected_revision: int,
    ) -> SemanticMemory:
        allowed = {"approve", "reject", "dispute", "retract", "supersede"}
        if action not in allowed:
            raise ValueError("审核动作必须是 approve、reject、dispute、retract 或 supersede")
        db = self._db()
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM memories WHERE memory_id = ?", (memory_id,)).fetchone()
        if row is None:
            db.rollback()
            raise MemoryNotFoundError(memory_id)
        actual_revision = int(row["revision"])
        if actual_revision != expected_revision:
            db.rollback()
            raise MemoryRevisionConflictError(expected_revision, actual_revision)
        status = {
            "approve": MemoryStatus.APPROVED,
            "reject": MemoryStatus.REJECTED,
            "dispute": MemoryStatus.DISPUTED,
            "retract": MemoryStatus.RETRACTED,
            "supersede": MemoryStatus.SUPERSEDED,
        }[action]
        revision = actual_revision + 1
        now = utc_now()
        db.execute(
            "UPDATE memories SET status = ?, revision = ?, updated_at = ?, review_reason = ? WHERE memory_id = ?",
            (status.value, revision, now, reason, memory_id),
        )
        db.execute(
            "INSERT INTO memory_reviews (review_id, memory_id, action, actor, reason, expected_revision, result_revision, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (f"review-{uuid.uuid4().hex}", memory_id, action, actor, reason, expected_revision, revision, now),
        )
        if action == "retract":
            db.execute(
                "INSERT OR IGNORE INTO memory_tombstones (target_type, target_key, scope, reason, created_at) VALUES ('fingerprint', ?, ?, ?, ?)",
                (row["fingerprint"], row["scope"], reason, now),
            )
            for evidence_id in self._evidence_ids(memory_id):
                db.execute(
                    "INSERT OR IGNORE INTO memory_tombstones (target_type, target_key, scope, reason, created_at) VALUES ('evidence', ?, ?, ?, ?)",
                    (evidence_id, row["scope"], reason, now),
                )
            db.execute(
                "UPDATE memory_jobs SET status = 'cancelled', updated_at = ?, error = ? WHERE candidate_id IN (SELECT candidate_id FROM memory_candidates WHERE fingerprint = ?)",
                (now, "记忆已撤回", row["fingerprint"]),
            )
            db.execute(
                "INSERT INTO memory_sync_jobs (job_id, memory_id, revision, action, status, backend, created_at) VALUES (?, ?, ?, 'delete', 'queued', 'hindsight', ?)",
                (f"sync-{uuid.uuid4().hex}", memory_id, revision, now),
            )
        db.commit()
        return self.get_memory(memory_id)

    def set_hindsight_ref(self, memory_id: str, *, expected_revision: int, hindsight_ref: str) -> SemanticMemory:
        db = self._db()
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT revision FROM memories WHERE memory_id = ?", (memory_id,)).fetchone()
        if row is None:
            db.rollback()
            raise MemoryNotFoundError(memory_id)
        actual_revision = int(row["revision"])
        if actual_revision != expected_revision:
            db.rollback()
            raise MemoryRevisionConflictError(expected_revision, actual_revision)
        db.execute(
            "UPDATE memories SET hindsight_ref = ?, updated_at = ? WHERE memory_id = ?",
            (hindsight_ref, utc_now(), memory_id),
        )
        db.execute(
            "UPDATE memory_sync_jobs SET status = 'succeeded', revision = ? WHERE memory_id = ? AND action = 'retain' AND status = 'queued'",
            (expected_revision, memory_id),
        )
        db.commit()
        return self.get_memory(memory_id)

    def sync_jobs(self, status: str | None = None) -> list[dict[str, object]]:
        if status is None:
            rows = self._db().execute("SELECT * FROM memory_sync_jobs ORDER BY created_at, job_id")
        else:
            rows = self._db().execute("SELECT * FROM memory_sync_jobs WHERE status = ? ORDER BY created_at, job_id", (status,))
        return [dict(row) for row in rows]

    def mark_sync_job(self, job_id: str, status: str) -> None:
        self._db().execute("UPDATE memory_sync_jobs SET status = ? WHERE job_id = ?", (status, job_id))
        self._db().commit()

    def approved_by_ids(self, memory_ids: Iterable[str]) -> list[SemanticMemory]:
        ids = tuple(dict.fromkeys(memory_ids))
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        rows = self._db().execute(
            f"SELECT * FROM memories WHERE memory_id IN ({placeholders}) AND status = 'approved' ORDER BY created_at, memory_id",
            ids,
        ).fetchall()
        return [self._memory_from_row(row) for row in rows]

    def approved_memories(
        self,
        *,
        subject: str | None = None,
        scope: str | None = None,
        as_of: str | None = None,
    ) -> list[SemanticMemory]:
        conditions = ["status = 'approved'"]
        values: list[object] = []
        if subject:
            conditions.append("subject = ?")
            values.append(subject)
        if scope:
            conditions.append("scope = ?")
            values.append(scope)
        if as_of:
            conditions.append("(valid_from IS NULL OR valid_from <= ?)")
            values.append(as_of)
            conditions.append("(valid_to IS NULL OR valid_to >= ?)")
            values.append(as_of)
        rows = self._db().execute(
            f"SELECT * FROM memories WHERE {' AND '.join(conditions)} ORDER BY confidence DESC, created_at, memory_id",
            values,
        ).fetchall()
        return [self._memory_from_row(row) for row in rows]

    def list_scopes(self) -> tuple[str, ...]:
        rows = self._db().execute("SELECT DISTINCT scope FROM memories ORDER BY scope").fetchall()
        return tuple(str(row[0]) for row in rows)

    def reviews(self, memory_id: str) -> list[dict[str, object]]:
        rows = self._db().execute(
            "SELECT action, actor, reason, expected_revision, result_revision, created_at FROM memory_reviews WHERE memory_id = ? ORDER BY created_at, review_id",
            (memory_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def _has_conflict(self, candidate: ExtractionCandidate) -> bool:
        rows = self._db().execute(
            """
            SELECT value, valid_from, valid_to FROM memories
            WHERE subject = ? AND predicate = ? AND scope = ?
              AND status IN ('pending', 'approved', 'disputed') AND value != ?
            """,
            (candidate.subject, candidate.predicate, candidate.scope, candidate.value),
        ).fetchall()
        return any(_time_ranges_overlap(candidate.valid_from, candidate.valid_to, row["valid_from"], row["valid_to"]) for row in rows)

    def _evidence_ids(self, memory_id: str) -> list[str]:
        return [str(row[0]) for row in self._db().execute("SELECT evidence_id FROM memory_evidence WHERE memory_id = ?", (memory_id,))]

    @staticmethod
    def _is_tombstoned(db: sqlite3.Connection, target_type: str, target_key: str, scope: str) -> bool:
        return db.execute(
            "SELECT 1 FROM memory_tombstones WHERE target_type = ? AND target_key = ? AND scope IN (?, '*')",
            (target_type, target_key, scope),
        ).fetchone() is not None

    def _memory_from_row(self, row: sqlite3.Row) -> SemanticMemory:
        evidence = self._db().execute(
            "SELECT evidence_id, evidence_version FROM memory_evidence WHERE memory_id = ? ORDER BY evidence_id, evidence_version",
            (row["memory_id"],),
        ).fetchall()
        return SemanticMemory(
            memory_id=row["memory_id"], content=row["content"], subject=row["subject"], predicate=row["predicate"],
            value=row["value"], kind=row["kind"], scope=row["scope"], sensitivity=row["sensitivity"],
            confidence=float(row["confidence"]), valid_from=row["valid_from"], valid_to=row["valid_to"],
            evidence_ids=tuple(item["evidence_id"] for item in evidence),
            evidence_versions=tuple(int(item["evidence_version"]) for item in evidence),
            status=MemoryStatus(row["status"]), revision=int(row["revision"]), hindsight_ref=row["hindsight_ref"],
            supersedes_id=row["supersedes_id"], created_at=row["created_at"], updated_at=row["updated_at"], review_reason=row["review_reason"],
        )


def _candidate_from_row(
    row: sqlite3.Row,
    *,
    status: CandidateStatus | None = None,
    attempts: int | None = None,
    updated_at: str | None = None,
) -> ExtractionCandidate:
    return ExtractionCandidate(
        candidate_id=row["candidate_id"], fingerprint=row["fingerprint"], content=row["content"],
        subject=row["subject"], predicate=row["predicate"], value=row["value"], kind=row["kind"],
        scope=row["scope"], sensitivity=row["sensitivity"], confidence=float(row["confidence"]),
        valid_from=row["valid_from"], valid_to=row["valid_to"],
        evidence_ids=tuple(json.loads(row["evidence_ids"])), evidence_versions=tuple(json.loads(row["evidence_versions"])),
        source_role=row["source_role"], status=status or CandidateStatus(row["status"]),
        attempts=attempts if attempts is not None else int(row["attempts"]),
        created_at=row["created_at"], updated_at=updated_at or row["updated_at"], error=row["error"],
    )


def _fingerprint(subject: str, predicate: str, value: str, kind: str, scope: str, valid_from: str | None, valid_to: str | None) -> str:
    payload = "\x1f".join((subject, predicate, value, kind, scope, valid_from or "", valid_to or ""))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _time_ranges_overlap(first_start: str | None, first_end: str | None, second_start: str | None, second_end: str | None) -> bool:
    return (first_end is None or second_start is None or first_end >= second_start) and (second_end is None or first_start is None or second_end >= first_start)


def _lease_time(seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="seconds")
