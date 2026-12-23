"""两个传输入口共用的任务命令、权限与错误。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from pydantic import ValidationError as InputError

from ..memory.backend import MemoryBackend
from ..memory.service import MEMORY_OPERATIONS, MemoryAccessError, MemoryOperation, MemoryService, MemoryUnavailableError
from ..tasks import (
    DatabaseBusyError,
    DuplicateTaskError,
    InvalidStatusTransitionError,
    RevisionConflictError,
    Task,
    TaskNotFoundError,
    TaskStatus,
    TaskStore,
    ValidationError,
)

Identifier = Annotated[str, StringConstraints(min_length=1, max_length=256)]
Text = Annotated[str, StringConstraints(max_length=8192)]
Limit = Annotated[int, Field(ge=1, le=1000)]
Revision = Annotated[int, Field(ge=1, le=2**63 - 1)]
Status = Annotated[TaskStatus, Field(strict=False)]
References = Annotated[list[Annotated[str, StringConstraints(max_length=512)]], Field(max_length=100)]
DEFAULT_DECISION_LIMIT = 20


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class Principal(Input):
    actor: Identifier
    project_id: Identifier
    can_write: bool = False
    read_all_projects: bool = False
    can_read_memory: bool = False
    can_read_restricted: bool = False
    can_review_memory: bool = False
    allowed_memory_scopes: list[Identifier] = Field(default_factory=list)
    allowed_purposes: list[Identifier] = Field(default_factory=list)


class TaskId(Input):
    task_id: Identifier


class ListTasks(Input):
    status: Status | None = None
    limit: Limit = 100


class CreateTask(Input):
    request_id: Identifier
    goal: Text
    next_action: Text | None = None
    owner: Identifier | None = None
    evidence_refs: References = Field(default_factory=list)


class TaskMutation(TaskId):
    expected_revision: Revision
    reason: Text | None = None
    evidence_refs: References = Field(default_factory=list)


class UpdateTask(TaskMutation):
    goal: Text | None = None
    next_action: Text | None = None
    blocker: Text | None = None
    owner: Identifier | None = None


class TransitionTask(TaskMutation):
    to_status: Status
    verification: Text | None = None
    next_action: Text | None = None


class HandoffTask(TaskId):
    recent_limit: Limit = 20
    decision_limit: Annotated[int, Field(ge=1, le=100)] = DEFAULT_DECISION_LIMIT
    decisions_before_revision: Revision | None = None


@dataclass(frozen=True)
class Operation:
    schema: type[Input]
    description: str
    writes: bool = False


OPERATIONS = {
    "list_tasks": Operation(ListTasks, "List tasks in the caller's allowed projects."),
    "get_task": Operation(TaskId, "Read the current task snapshot and revision."),
    "handoff_task": Operation(HandoffTask, "Read a task snapshot, recent events, and a page of recorded decisions."),
    "create_task": Operation(
        CreateTask, "Create a task using a project-local request ID. Use the returned task_id to continue.", writes=True,
    ),
    "update_task": Operation(UpdateTask, "Update fields or record a decision at the current revision.", writes=True),
    "transition_task": Operation(TransitionTask, "Transition a task. Completion requires a verification result.", writes=True),
}


class GatewayError(Exception):
    def __init__(self, status: int, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.status = status
        self.payload = {"code": code, "message": message, **details}


class TaskGateway:
    def __init__(
        self,
        database: Path,
        *,
        evidence_database: Path | None = None,
        memory_database: Path | None = None,
        memory_backend: MemoryBackend | None = None,
    ) -> None:
        self.database = database
        self.memory_service = None
        if evidence_database is not None and memory_database is not None:
            self.memory_service = MemoryService(
                evidence_database=evidence_database, memory_database=memory_database, backend=memory_backend,
            )

    def operations_for(self, principal: Principal) -> dict[str, Operation | MemoryOperation]:
        operations: dict[str, Operation | MemoryOperation] = dict(OPERATIONS)
        if self.memory_service is not None and principal.can_read_memory:
            operations.update(MEMORY_OPERATIONS)
        return operations

    def call(self, principal: Principal, name: str, arguments: dict[str, Any]) -> Any:
        operation = self.operations_for(principal).get(name)
        if operation is None and name in MEMORY_OPERATIONS and self.memory_service is not None:
            raise GatewayError(403, "forbidden", "This identity has no semantic memory access.")
        if operation is None:
            raise GatewayError(404, "unknown_operation", "Unknown task operation.")
        if operation.writes and not principal.can_write:
            raise GatewayError(403, "forbidden", "This identity has read-only task access.")
        try:
            values = operation.schema.model_validate(arguments).model_dump(exclude_unset=True)
        except InputError as exc:
            raise GatewayError(400, "invalid_arguments", "Arguments do not match the operation schema.") from exc
        if name in MEMORY_OPERATIONS:
            try:
                return self.memory_service.call(principal, name, values) if self.memory_service is not None else None
            except MemoryAccessError as exc:
                raise GatewayError(403, "forbidden", str(exc)) from exc
            except MemoryUnavailableError as exc:
                raise GatewayError(503, "memory_unavailable", str(exc)) from exc
            except (FileNotFoundError, OSError) as exc:
                raise GatewayError(503, "evidence_unavailable", "Evidence database is unavailable.") from exc
            except ValueError as exc:
                raise GatewayError(400, "invalid_arguments", str(exc)) from exc
        try:
            with TaskStore(self.database) as store:
                return self._call(store, principal, name, values)
        except TaskNotFoundError as exc:
            raise GatewayError(404, "task_not_found", "Task not found in the allowed projects.") from exc
        except RevisionConflictError as exc:
            raise GatewayError(
                409, "revision_conflict", "Refresh the task before retrying.",
                expected_revision=exc.expected_revision, actual_revision=exc.actual_revision,
            ) from exc
        except DuplicateTaskError as exc:
            raise GatewayError(409, "duplicate_task", "Task ID already used with different creation parameters.") from exc
        except InvalidStatusTransitionError as exc:
            raise GatewayError(409, "invalid_transition", str(exc)) from exc
        except ValidationError as exc:
            raise GatewayError(400, "invalid_arguments", str(exc)) from exc
        except DatabaseBusyError as exc:
            raise GatewayError(503, "database_busy", "Task database is busy. Try again.") from exc
        except (sqlite3.Error, OSError, UnicodeError) as exc:
            raise GatewayError(500, "database_error", "Task database operation failed.") from exc

    @staticmethod
    def _require_project(principal: Principal, task: Task) -> Task:
        if task.project_id != principal.project_id:
            raise TaskNotFoundError(task.task_id)
        return task

    def _call(self, store: TaskStore, principal: Principal, name: str, values: dict[str, Any]) -> Any:
        if name == "list_tasks":
            project_id = None if principal.read_all_projects else principal.project_id
            return [task.to_view() for task in store.list_tasks(project_id=project_id, **values)]
        if name == "create_task":
            # 创建键只在项目内重用。后续查询和 CLI 使用返回的持久任务 ID。
            identity = json.dumps([principal.project_id, values.pop("request_id")], ensure_ascii=True).encode("ascii")
            task_id = f"gw-{hashlib.sha256(identity).hexdigest()}"
            try:
                return store.create_task(
                    task_id, project_id=principal.project_id, actor=principal.actor, **values,
                ).to_view()
            except DuplicateTaskError:
                self._require_project(principal, store.get_task(task_id))
                raise

        current = store.get_task(values["task_id"])
        if OPERATIONS[name].writes or not principal.read_all_projects:
            self._require_project(principal, current)
        if name == "get_task":
            return current.to_view()
        if name == "handoff_task":
            values.setdefault("decision_limit", DEFAULT_DECISION_LIMIT)
            return store.get_handoff(**values).to_dict()
        if name == "update_task":
            return store.update_task(actor=principal.actor, **values).to_view()
        return store.transition_task(actor=principal.actor, **values).to_view()
