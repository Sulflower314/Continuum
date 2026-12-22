"""语义记忆和提取队列的数据结构。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class MemoryStatus(StrEnum):
    """记忆的本地审核状态。"""

    PENDING = "pending"
    APPROVED = "approved"
    DISPUTED = "disputed"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"
    RETRACTED = "retracted"


class CandidateStatus(StrEnum):
    QUEUED = "queued"
    PROCESSING = "processing"
    READY = "ready"
    REJECTED = "rejected"
    FAILED = "failed"


@dataclass(frozen=True)
class ExtractionCandidate:
    candidate_id: str
    fingerprint: str
    content: str
    subject: str
    predicate: str
    value: str
    kind: str
    scope: str
    sensitivity: str
    confidence: float
    valid_from: str | None
    valid_to: str | None
    evidence_ids: tuple[str, ...]
    evidence_versions: tuple[int, ...]
    source_role: str
    status: CandidateStatus
    attempts: int
    created_at: str
    updated_at: str
    error: str | None


@dataclass(frozen=True)
class SemanticMemory:
    memory_id: str
    content: str
    subject: str
    predicate: str
    value: str
    kind: str
    scope: str
    sensitivity: str
    confidence: float
    valid_from: str | None
    valid_to: str | None
    evidence_ids: tuple[str, ...]
    evidence_versions: tuple[int, ...]
    status: MemoryStatus
    revision: int
    hindsight_ref: str | None
    supersedes_id: str | None
    created_at: str
    updated_at: str
    review_reason: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "memory_id": self.memory_id,
            "content": self.content,
            "subject": self.subject,
            "predicate": self.predicate,
            "value": self.value,
            "kind": self.kind,
            "scope": self.scope,
            "sensitivity": self.sensitivity,
            "confidence": self.confidence,
            "valid_from": self.valid_from,
            "valid_to": self.valid_to,
            "evidence_ids": list(self.evidence_ids),
            "evidence_versions": list(self.evidence_versions),
            "status": self.status.value,
            "revision": self.revision,
            "hindsight_ref": self.hindsight_ref,
            "supersedes_id": self.supersedes_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "review_reason": self.review_reason,
        }


@dataclass(frozen=True)
class RecallItem:
    memory_id: str
    content: str
    subject: str
    kind: str
    scope: str
    sensitivity: str
    confidence: float
    valid_from: str | None
    valid_to: str | None
    evidence_ids: tuple[str, ...]
    backend_score: float | None = None
    token_cost: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "memory_id": self.memory_id,
            "content": self.content,
            "subject": self.subject,
            "kind": self.kind,
            "scope": self.scope,
            "sensitivity": self.sensitivity,
            "confidence": self.confidence,
            "valid_from": self.valid_from,
            "valid_to": self.valid_to,
            "evidence_ids": list(self.evidence_ids),
            "backend_score": self.backend_score,
            "token_cost": self.token_cost,
        }
