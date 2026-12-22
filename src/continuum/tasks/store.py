"""独立的 SQLite 任务快照和事件流。"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .models import Handoff, Task, TaskEvent, TaskStatus


SCHEMA_VERSION = 2
TASK_APPLICATION_ID = 0x43544D54
_UNSET = object()
_STATUS_VALUES = tuple(status.value for status in TaskStatus)
_TERMINAL_STATUSES = {TaskStatus.COMPLETED.value, TaskStatus.CANCELLED.value}
_ALLOWED_TRANSITIONS = {
    TaskStatus.TODO.value: {
        TaskStatus.IN_PROGRESS.value,
        TaskStatus.BLOCKED.value,
        TaskStatus.NEEDS_USER.value,
        TaskStatus.COMPLETED.value,
        TaskStatus.CANCELLED.value,
    },
    TaskStatus.IN_PROGRESS.value: {
        TaskStatus.TODO.value,
        TaskStatus.BLOCKED.value,
        TaskStatus.NEEDS_USER.value,
        TaskStatus.COMPLETED.value,
        TaskStatus.CANCELLED.value,
    },
    TaskStatus.BLOCKED.value: {
        TaskStatus.IN_PROGRESS.value,
        TaskStatus.NEEDS_USER.value,
        TaskStatus.CANCELLED.value,
    },
    TaskStatus.NEEDS_USER.value: {
        TaskStatus.IN_PROGRESS.value,
        TaskStatus.BLOCKED.value,
        TaskStatus.COMPLETED.value,
        TaskStatus.CANCELLED.value,
    },
    TaskStatus.COMPLETED.value: set(),
    TaskStatus.CANCELLED.value: set(),
}


class TaskStoreError(Exception):
    """任务库错误基类。"""


class ValidationError(TaskStoreError, ValueError):
    """输入不符合任务协议。"""


class TaskNotFoundError(TaskStoreError, KeyError):
    """任务不存在。"""


class DuplicateTaskError(TaskStoreError):
    """任务 ID 已存在。"""


class RevisionConflictError(TaskStoreError):
    """调用方使用了过期 revision。"""

    def __init__(self, task_id: str, expected_revision: int, actual_revision: int) -> None:
        self.task_id = task_id
        self.expected_revision = expected_revision
        self.actual_revision = actual_revision
        super().__init__(
            f"任务 {task_id} 的 revision 已从 {expected_revision} 变为 {actual_revision}"
        )


class InvalidStatusTransitionError(TaskStoreError):
    """状态转换不符合任务状态机。"""


class DatabaseBusyError(TaskStoreError):
    """任务库在超时时间内仍被占用。"""


def utc_now() -> str:
    """返回带时区的 UTC 时间。"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class TaskStore:
    """管理独立任务数据库中的快照和追加式事件。"""

    def __init__(self, database_path: Path | str) -> None:
        self.database_path = Path(database_path)
        self.connection: sqlite3.Connection | None = None

    def __enter__(self) -> "TaskStore":
        self.open()
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        self.close()

    def open(self) -> None:
        if self.connection is not None:
            return
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.connection = sqlite3.connect(self.database_path, timeout=5)
            self.connection.row_factory = sqlite3.Row
            self.connection.execute("PRAGMA foreign_keys = ON")
            self.connection.execute("PRAGMA busy_timeout = 5000")
            self._create_schema()
        except sqlite3.OperationalError as error:
            self.close()
            if "locked" in str(error).lower() or "busy" in str(error).lower():
                raise DatabaseBusyError(str(error)) from error
            raise
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        if self.connection is not None:
            self.connection.close()
            self.connection = None

    def initialize(self) -> None:
        """显式初始化任务库，重复调用不会改变数据。"""
        self._db()

    def _db(self) -> sqlite3.Connection:
        if self.connection is None:
            raise RuntimeError("TaskStore 尚未打开")
        return self.connection

    def _create_schema(self) -> None:
        db = self._db()
        application_id = int(db.execute("PRAGMA application_id").fetchone()[0])
        if application_id not in (0, TASK_APPLICATION_ID):
            raise ValidationError("数据库不是 Continuum 任务库")
        user_version = int(db.execute("PRAGMA user_version").fetchone()[0])
        if user_version > SCHEMA_VERSION:
            raise ValidationError(f"不支持的任务库版本 {user_version}")
        if application_id == TASK_APPLICATION_ID and user_version == SCHEMA_VERSION:
            columns = {row[1] for row in db.execute("PRAGMA table_info(task_events)")}
            if {"verification", "user_confirmed"} <= columns:
                return
        if application_id == 0 and user_version == 0:
            tables = {
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            if tables - {"tasks", "task_events"}:
                raise ValidationError("数据库已经被其他模块使用")
        db.executescript(
            """
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS tasks (
                task_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                goal TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN (
                    'todo', 'in_progress', 'blocked', 'needs_user', 'completed', 'cancelled'
                )),
                next_action TEXT,
                blocker TEXT,
                owner TEXT,
                revision INTEGER NOT NULL CHECK (revision >= 1),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS task_events (
                event_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                revision INTEGER NOT NULL CHECK (revision >= 1),
                event_type TEXT NOT NULL,
                before_json TEXT,
                after_json TEXT NOT NULL,
                actor TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                reason TEXT,
                verification TEXT,
                evidence_refs_json TEXT NOT NULL,
                user_confirmed INTEGER CHECK (user_confirmed IN (0, 1)),
                UNIQUE (task_id, revision),
                FOREIGN KEY (task_id) REFERENCES tasks(task_id)
            );

            CREATE INDEX IF NOT EXISTS idx_tasks_project_status
                ON tasks(project_id, status, task_id);
            CREATE INDEX IF NOT EXISTS idx_task_events_task_revision
                ON task_events(task_id, revision);
            """
        )
        columns = {row[1] for row in db.execute("PRAGMA table_info(task_events)")}
        if "verification" not in columns:
            db.execute("ALTER TABLE task_events ADD COLUMN verification TEXT")
        # 旧事件可能没有独立的确认标记。保留 NULL，不从自由文本推断。
        if "user_confirmed" not in columns:
            db.execute(
                "ALTER TABLE task_events ADD COLUMN user_confirmed INTEGER "
                "CHECK (user_confirmed IN (0, 1))"
            )
        db.execute(f"PRAGMA application_id = {TASK_APPLICATION_ID}")
        db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        db.commit()

    def create_task(
        self,
        task_id: str,
        project_id: str,
        goal: str,
        *,
        actor: str,
        next_action: str | None = None,
        owner: str | None = None,
        evidence_refs: Iterable[str] = (),
    ) -> Task:
        task_id = _required_text(task_id, "task_id")
        project_id = _required_text(project_id, "project_id")
        goal = _required_text(goal, "goal")
        actor = _required_text(actor, "actor")
        refs = _validate_evidence_refs(evidence_refs)
        now = utc_now()
        task = Task(
            task_id=task_id,
            project_id=project_id,
            goal=goal,
            status=TaskStatus.TODO.value,
            next_action=_optional_text(next_action, "next_action"),
            blocker=None,
            owner=_optional_text(owner, "owner"),
            revision=1,
            created_at=now,
            updated_at=now,
        )
        db = self._db()
        try:
            self._begin_write(db)
            existing_row = db.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            if existing_row is not None:
                existing = _task_from_row(existing_row)
                creation = db.execute(
                    "SELECT after_json, actor, evidence_refs_json FROM task_events "
                    "WHERE task_id = ? AND revision = 1 AND event_type = 'created'",
                    (task_id,),
                ).fetchone()
                original = json.loads(creation["after_json"]) if creation is not None else {}
                same_request = (
                    creation is not None
                    and original["project_id"] == task.project_id
                    and original["goal"] == task.goal
                    and original["next_action"] == task.next_action
                    and original["owner"] == task.owner
                    and creation["actor"] == actor
                    and tuple(json.loads(creation["evidence_refs_json"])) == refs
                )
                if same_request:
                    db.commit()
                    return existing
                raise DuplicateTaskError(f"任务 {task_id} 已存在且创建参数冲突")
            db.execute(
                """
                INSERT INTO tasks (
                    task_id, project_id, goal, status, next_action, blocker, owner,
                    revision, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task.task_id,
                    task.project_id,
                    task.goal,
                    task.status,
                    task.next_action,
                    task.blocker,
                    task.owner,
                    task.revision,
                    task.created_at,
                    task.updated_at,
                ),
            )
            self._insert_event(db, task, None, "created", actor, now, refs)
            db.commit()
            return task
        except Exception:
            db.rollback()
            raise

    def get_task(self, task_id: str) -> Task:
        row = self._db().execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            raise TaskNotFoundError(task_id)
        return _task_from_row(row)

    def list_tasks(
        self,
        *,
        project_id: str | None = None,
        status: str | TaskStatus | None = None,
        limit: int = 100,
    ) -> list[Task]:
        if limit < 1 or limit > 1000:
            raise ValidationError("limit 必须在 1 到 1000 之间")
        conditions: list[str] = []
        parameters: list[Any] = []
        if project_id is not None:
            conditions.append("project_id = ?")
            parameters.append(project_id)
        if status is not None:
            resolved_status = _status_value(status)
            conditions.append("status = ?")
            parameters.append(resolved_status)
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        rows = self._db().execute(
            f"SELECT * FROM tasks {where} ORDER BY updated_at DESC, task_id LIMIT ?",
            [*parameters, limit],
        ).fetchall()
        return [_task_from_row(row) for row in rows]

    def update_task(
        self,
        task_id: str,
        *,
        expected_revision: int,
        actor: str,
        goal: str | None | object = _UNSET,
        next_action: str | None | object = _UNSET,
        blocker: str | None | object = _UNSET,
        owner: str | None | object = _UNSET,
        reason: str | None = None,
        evidence_refs: Iterable[str] = (),
    ) -> Task:
        actor = _required_text(actor, "actor")
        refs = _validate_evidence_refs(evidence_refs)
        changes = {"goal": goal, "next_action": next_action, "blocker": blocker, "owner": owner}
        if reason is not None:
            reason = _optional_text(reason, "reason")
        if all(value is _UNSET for value in changes.values()) and not reason and not refs:
            raise ValidationError("至少提供一个要更新的字段，或记录理由和证据")
        db = self._db()
        try:
            self._begin_write(db)
            current = self._locked_task(db, task_id, expected_revision)
            if current.status in _TERMINAL_STATUSES:
                raise ValidationError("终态任务必须先显式 reopen")
            values = current.to_dict()
            for field, value in changes.items():
                if value is not _UNSET:
                    values[field] = (
                        _required_text(value, field)
                        if field == "goal"
                        else _optional_text(value, field)
                    )
            fields_changed = any(
                values[field] != getattr(current, field)
                for field in changes
                if changes[field] is not _UNSET
            )
            if not fields_changed and not reason and not refs:
                raise ValidationError("更新内容没有变化，也没有记录理由或证据")
            updated = _task_from_values(values, revision=current.revision + 1, updated_at=utc_now())
            event_type = "updated" if fields_changed else "noted"
            self._save_revision(db, current, updated, event_type, actor, reason, None, refs)
            db.commit()
            return updated
        except Exception:
            db.rollback()
            raise

    def transition_task(
        self,
        task_id: str,
        to_status: str | TaskStatus,
        *,
        expected_revision: int,
        actor: str,
        reason: str | None = None,
        verification: str | None = None,
        user_confirmed: bool = False,
        next_action: str | None | object = _UNSET,
        evidence_refs: Iterable[str] = (),
    ) -> Task:
        actor = _required_text(actor, "actor")
        target = _status_value(to_status)
        refs = _validate_evidence_refs(evidence_refs)
        reason = _optional_text(reason, "reason")
        verification = _optional_text(verification, "verification")
        if not isinstance(user_confirmed, bool):
            raise ValidationError("user_confirmed 必须是布尔值")
        db = self._db()
        try:
            self._begin_write(db)
            current = self._locked_task(db, task_id, expected_revision)
            if target not in _ALLOWED_TRANSITIONS[current.status]:
                raise InvalidStatusTransitionError(
                    f"不允许从 {current.status} 转换为 {target}"
                )
            if target in {
                TaskStatus.BLOCKED.value,
                TaskStatus.NEEDS_USER.value,
                TaskStatus.CANCELLED.value,
            } and not reason:
                raise ValidationError(f"转换为 {target} 时必须填写 reason")
            if target == TaskStatus.COMPLETED.value:
                if not verification and not user_confirmed:
                    raise ValidationError("完成任务时必须填写 verification 或 user_confirmed")
                if reason is None:
                    reason = verification or "user_confirmed"
            values = current.to_dict()
            values["status"] = target
            values["blocker"] = reason if target == TaskStatus.BLOCKED.value else None
            if next_action is not _UNSET:
                values["next_action"] = _optional_text(next_action, "next_action")
            updated = _task_from_values(values, revision=current.revision + 1, updated_at=utc_now())
            self._save_revision(
                db,
                current,
                updated,
                "transitioned",
                actor,
                reason,
                verification,
                refs,
                user_confirmed=user_confirmed,
            )
            db.commit()
            return updated
        except Exception:
            db.rollback()
            raise

    def reopen_task(
        self,
        task_id: str,
        *,
        expected_revision: int,
        actor: str,
        reason: str,
        evidence_refs: Iterable[str] = (),
    ) -> Task:
        actor = _required_text(actor, "actor")
        reason = _required_text(reason, "reason")
        refs = _validate_evidence_refs(evidence_refs)
        db = self._db()
        try:
            self._begin_write(db)
            current = self._locked_task(db, task_id, expected_revision)
            if current.status not in _TERMINAL_STATUSES:
                raise ValidationError("只有 completed 或 cancelled 任务可以 reopen")
            values = current.to_dict()
            values["status"] = TaskStatus.TODO.value
            values["blocker"] = None
            updated = _task_from_values(values, revision=current.revision + 1, updated_at=utc_now())
            self._save_revision(db, current, updated, "reopened", actor, reason, None, refs)
            db.commit()
            return updated
        except Exception:
            db.rollback()
            raise

    def list_events(self, task_id: str, *, after_revision: int = 0, limit: int = 100) -> list[TaskEvent]:
        if after_revision < 0:
            raise ValidationError("after_revision 不能小于 0")
        if limit < 1 or limit > 1000:
            raise ValidationError("limit 必须在 1 到 1000 之间")
        self.get_task(task_id)
        rows = self._db().execute(
            "SELECT * FROM task_events WHERE task_id = ? AND revision > ? ORDER BY revision LIMIT ?",
            (task_id, after_revision, limit),
        ).fetchall()
        return [_event_from_row(row) for row in rows]

    def get_handoff(
        self,
        task_id: str,
        *,
        recent_limit: int = 20,
        decision_limit: int | None = None,
        decisions_before_revision: int | None = None,
    ) -> Handoff:
        if recent_limit < 1 or recent_limit > 1000:
            raise ValidationError("recent_limit 必须在 1 到 1000 之间")
        if decision_limit is not None and not 1 <= decision_limit <= 1000:
            raise ValidationError("decision_limit 必须在 1 到 1000 之间")
        if decisions_before_revision is not None and not 1 <= decisions_before_revision < 2**63:
            raise ValidationError("decisions_before_revision 必须是有效的正 revision")
        db = self._db()
        db.execute("BEGIN")
        try:
            row = db.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                raise TaskNotFoundError(task_id)
            task = _task_from_row(row)
            event_rows = db.execute(
                "SELECT * FROM task_events WHERE task_id = ? ORDER BY revision DESC LIMIT ?",
                (task_id, recent_limit + 1),
            ).fetchall()
            decision_conditions = ["task_id = ?", "(reason IS NOT NULL OR evidence_refs_json != '[]')"]
            decision_parameters: list[Any] = [task_id]
            if decisions_before_revision is not None:
                decision_conditions.append("revision < ?")
                decision_parameters.append(decisions_before_revision)
            decision_parameters.append(-1 if decision_limit is None else decision_limit + 1)
            decision_rows = db.execute(
                f"SELECT * FROM task_events WHERE {' AND '.join(decision_conditions)} "
                "ORDER BY revision DESC LIMIT ?",
                decision_parameters,
            ).fetchall()
            next_decisions_before_revision = None
            if decision_limit is not None and len(decision_rows) > decision_limit:
                decision_rows = decision_rows[:decision_limit]
                next_decisions_before_revision = decision_rows[-1]["revision"]
            has_more = len(event_rows) > recent_limit
            events = tuple(_event_from_row(item) for item in reversed(event_rows[:recent_limit]))
            decisions = tuple(_event_from_row(item) for item in reversed(decision_rows))
            return Handoff(SCHEMA_VERSION, task, events, decisions, has_more, next_decisions_before_revision)
        finally:
            db.rollback()

    def _locked_task(self, db: sqlite3.Connection, task_id: str, expected_revision: int) -> Task:
        if not isinstance(expected_revision, int) or expected_revision < 1:
            raise ValidationError("expected_revision 必须是正整数")
        row = db.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            raise TaskNotFoundError(task_id)
        current = _task_from_row(row)
        if current.revision != expected_revision:
            raise RevisionConflictError(task_id, expected_revision, current.revision)
        return current

    def _begin_write(self, db: sqlite3.Connection) -> None:
        try:
            db.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as error:
            if "locked" in str(error).lower() or "busy" in str(error).lower():
                raise DatabaseBusyError(str(error)) from error
            raise

    def _save_revision(
        self,
        db: sqlite3.Connection,
        current: Task,
        updated: Task,
        event_type: str,
        actor: str,
        reason: str | None,
        verification: str | None,
        evidence_refs: tuple[str, ...],
        *,
        user_confirmed: bool = False,
    ) -> None:
        cursor = db.execute(
            """
            UPDATE tasks SET goal = ?, status = ?, next_action = ?, blocker = ?, owner = ?,
                revision = ?, updated_at = ?
            WHERE task_id = ? AND revision = ?
            """,
            (
                updated.goal,
                updated.status,
                updated.next_action,
                updated.blocker,
                updated.owner,
                updated.revision,
                updated.updated_at,
                updated.task_id,
                current.revision,
            ),
        )
        if cursor.rowcount != 1:
            raise RevisionConflictError(current.task_id, current.revision, updated.revision)
        self._insert_event(
            db,
            updated,
            current.to_dict(),
            event_type,
            actor,
            updated.updated_at,
            evidence_refs,
            reason,
            verification,
            user_confirmed=user_confirmed,
        )

    def _insert_event(
        self,
        db: sqlite3.Connection,
        task: Task,
        before: dict[str, Any] | None,
        event_type: str,
        actor: str,
        recorded_at: str,
        evidence_refs: tuple[str, ...],
        reason: str | None = None,
        verification: str | None = None,
        *,
        user_confirmed: bool = False,
    ) -> None:
        after = task.to_dict()
        db.execute(
            """
            INSERT INTO task_events (
                event_id, task_id, revision, event_type, before_json, after_json,
                actor, recorded_at, reason, verification, evidence_refs_json, user_confirmed
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                uuid.uuid4().hex,
                task.task_id,
                task.revision,
                event_type,
                json.dumps(before, ensure_ascii=False, sort_keys=True) if before is not None else None,
                json.dumps(after, ensure_ascii=False, sort_keys=True),
                actor,
                recorded_at,
                reason,
                verification,
                json.dumps(list(evidence_refs), ensure_ascii=False),
                int(user_confirmed),
            ),
        )


def _required_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{field} 必须是非空字符串")
    return value.strip()


def _optional_text(value: Any, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValidationError(f"{field} 必须是字符串或 None")
    value = value.strip()
    return value or None


def _status_value(value: str | TaskStatus) -> str:
    resolved = value.value if isinstance(value, TaskStatus) else value
    if resolved not in _STATUS_VALUES:
        raise ValidationError(f"未知任务状态 {resolved}")
    return resolved


def _validate_evidence_refs(values: Iterable[str]) -> tuple[str, ...]:
    if isinstance(values, str):
        values = (values,)
    result: list[str] = []
    for value in values:
        if not isinstance(value, str) or not value or "\n" in value or "\r" in value:
            raise ValidationError("evidence_ref 必须是非空单行字符串")
        if len(value.encode("utf-8")) > 512:
            raise ValidationError("evidence_ref 不能超过 512 字节")
        result.append(value)
    return tuple(result)


def _task_from_values(values: dict[str, Any], *, revision: int, updated_at: str) -> Task:
    return Task(
        task_id=values["task_id"],
        project_id=values["project_id"],
        goal=_required_text(values["goal"], "goal"),
        status=_status_value(values["status"]),
        next_action=_optional_text(values.get("next_action"), "next_action"),
        blocker=_optional_text(values.get("blocker"), "blocker"),
        owner=_optional_text(values.get("owner"), "owner"),
        revision=revision,
        created_at=values["created_at"],
        updated_at=updated_at,
    )


def _task_from_row(row: sqlite3.Row) -> Task:
    return Task(
        task_id=row["task_id"],
        project_id=row["project_id"],
        goal=row["goal"],
        status=row["status"],
        next_action=row["next_action"],
        blocker=row["blocker"],
        owner=row["owner"],
        revision=int(row["revision"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _event_from_row(row: sqlite3.Row) -> TaskEvent:
    return TaskEvent(
        event_id=row["event_id"],
        task_id=row["task_id"],
        revision=int(row["revision"]),
        event_type=row["event_type"],
        before=json.loads(row["before_json"]) if row["before_json"] is not None else None,
        after=json.loads(row["after_json"]),
        actor=row["actor"],
        recorded_at=row["recorded_at"],
        reason=row["reason"],
        verification=row["verification"],
        user_confirmed=bool(row["user_confirmed"]) if row["user_confirmed"] is not None else None,
        evidence_refs=tuple(json.loads(row["evidence_refs_json"])),
    )
