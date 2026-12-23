"""任务状态层的数据结构。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any


class TaskStatus(StrEnum):
    """任务生命周期状态。"""

    TODO = "todo"
    IN_PROGRESS = "in_progress"
    BLOCKED = "blocked"
    NEEDS_USER = "needs_user"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


_DISPLAY_STATUSES = {
    TaskStatus.TODO: "planned",
    TaskStatus.IN_PROGRESS: "active",
    TaskStatus.BLOCKED: "active",
    TaskStatus.NEEDS_USER: "active",
    TaskStatus.COMPLETED: "completed",
}


@dataclass(frozen=True)
class Task:
    """任务的当前快照。"""

    task_id: str
    project_id: str
    goal: str
    status: str
    next_action: str | None
    blocker: str | None
    owner: str | None
    revision: int
    created_at: str
    updated_at: str

    @property
    def display_name(self) -> str | None:
        status = _DISPLAY_STATUSES.get(self.status)
        if status is None:
            return None
        try:
            saved_at = datetime.fromisoformat(self.updated_at).astimezone()
        except ValueError:
            return None
        project = re.sub(r"[^a-z0-9]+", "_", self.project_id.casefold()).strip("_") or "project"
        return f"ctm-{status}-{saved_at:%Y%m%dT%H%M%S}-{project}-v{self.revision}"

    def to_view(self) -> dict[str, Any]:
        """记录对外的显示名称，保持任务事件的快照结构。"""
        return {**self.to_dict(), "display_name": self.display_name}

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "project_id": self.project_id,
            "goal": self.goal,
            "status": self.status,
            "next_action": self.next_action,
            "blocker": self.blocker,
            "owner": self.owner,
            "revision": self.revision,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class TaskEvent:
    """一次任务快照变更。"""

    event_id: str
    task_id: str
    revision: int
    event_type: str
    before: dict[str, Any] | None
    after: dict[str, Any]
    actor: str
    recorded_at: str
    reason: str | None
    verification: str | None
    evidence_refs: tuple[str, ...]
    user_confirmed: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "task_id": self.task_id,
            "revision": self.revision,
            "event_type": self.event_type,
            "before": self.before,
            "after": self.after,
            "actor": self.actor,
            "recorded_at": self.recorded_at,
            "reason": self.reason,
            "verification": self.verification,
            "user_confirmed": self.user_confirmed,
            "evidence_refs": list(self.evidence_refs),
        }


@dataclass(frozen=True)
class Handoff:
    """供下一个 Agent 接续工作的有限任务上下文。"""

    schema_version: int
    task: Task
    events: tuple[TaskEvent, ...]
    decisions: tuple[TaskEvent, ...]
    has_more_events: bool
    next_decisions_before_revision: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "task": self.task.to_view(),
            "events": [event.to_dict() for event in self.events],
            "decisions": [event.to_dict() for event in self.decisions],
            "has_more_events": self.has_more_events,
            "next_decisions_before_revision": self.next_decisions_before_revision,
        }
